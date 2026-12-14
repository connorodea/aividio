"""Topic -> script -> media -> narration -> captions -> timeline -> MP4.

Every stage writes its result into the job directory atomically. A re-run skips
stages whose output already exists, so retries resume instead of starting over.
"""

import hashlib
import json
import logging
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from video_studio.audio import GAP_MS, concat_wavs, wav_duration_ms
from video_studio.captions import Cue, cues_for_sentence, merge_short, to_srt
from video_studio.config import Settings
from video_studio.effects import (
    BUNDLED_AUDIO_SOURCE,
    load_library,
    plan_bundled_audio_effects,
    plan_effects,
    supplement_missing_audio_effects,
)
from video_studio.providers.base import MediaProvider, MediaResult, ProviderError, Script, ScriptProvider, TTSProvider
from video_studio.providers.budget import FallbackMediaProvider
from video_studio.render import RenderCancelled, RenderError, render, verify_output
from video_studio.templates import (
    DEFAULT_TEMPLATE,
    Look,
    Template,
    get_template,
    narration_gap_ms,
    narration_speed,
    resolve_look,
)
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionFont,
    CaptionPreset,
    CaptionWord,
    CutFx,
    Effects,
    Timeline,
    VisualClip,
)

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from video_studio.director.context import DirectorDeps
    from video_studio.research import Researcher
    from video_studio.voiceover import Transcribe, Voiceover

TAIL_MS = 600
# narration.json keys copied into the timeline's narration asset provenance.
NARRATOR_KEYS = (
    "engine",
    "voice",
    "speed",
    "source",
    "license",
    "upload_id",
    "model_id",
    "ai_generated",
    "watermark_id",
    "consent_attestation_sha256",
)
# Media providers that mean "AI visuals"; both use Replicate first when its token is set (see Settings).
AI_MEDIA_PROVIDERS = ("replicate", "fal", "openrouter_image", "dalle")
# A job's visuals (POST /v1/jobs "visuals"): paid AI images/clips, or free stock (Pexels/Pixabay, else procedural).
VISUALS = ("ai", "stock")
STAGES = ("research", "script", "media", "narration", "timeline", "render")
# Share of total wall time each stage takes on a typical offline run; used only for the progress bar.
STAGE_WEIGHTS = {"research": 0.04, "script": 0.02, "media": 0.08, "narration": 0.12, "timeline": 0.01, "render": 0.73}


class Cancelled(Exception):
    pass


@dataclass(frozen=True)
class CaptionChoice:
    """Per-job caption options for a generated video. All None keeps the template's own captions.

    `font_file` is the tenant's uploaded font; it is copied into the job directory so the timeline stays
    self-contained."""

    style: str | None = None
    emoji: bool | None = None
    font_id: str | None = None
    font_name: str | None = None
    font_file: Path | None = None
    font_sha256: str | None = None


@dataclass(frozen=True)
class Providers:
    script: ScriptProvider
    media: MediaProvider
    tts: TTSProvider
    # Medical-topic research and fact-checking; None means scripts are written without it.
    research: "Researcher | None" = None
    # Set when the director pipeline runs this job (docs/pipeline/PIPELINE.md).
    director: "DirectorDeps | None" = None
    # The per-job spend of each paid media tier this job can use.
    media_budgets: tuple = ()


def ai_visuals_available(settings: Settings) -> bool:
    """True when this server is set up for AI visuals: an AI media provider and its required API key."""
    if settings.media_provider == "openrouter_image":
        return bool(settings.openrouter_api_key)
    if settings.media_provider == "dalle":
        from video_studio.providers.openai_images import is_model_supported

        return bool(settings.openai_api_key) and is_model_supported(settings.openai_image_model)
    return settings.media_provider in AI_MEDIA_PROVIDERS and bool(settings.replicate_api_token or settings.fal_api_key)


def default_visuals(settings: Settings) -> str:
    """What a job that does not choose gets: AI on a server set to an AI media provider, so behaviour is unchanged
    (a server set to AI without a key still fails such jobs with a config error, as before)."""
    if settings.media_provider == "dalle" and not ai_visuals_available(settings):
        return "stock"
    return "ai" if settings.media_provider in AI_MEDIA_PROVIDERS else "stock"


@dataclass(frozen=True)
class VisualsChoice:
    requested: str | None  # the job's "visuals" option; None = the server default
    used: str  # "ai" | "stock"
    warning: str | None = None

    def provenance(self) -> dict:
        out: dict = {"requested": self.requested or "default", "used": self.used}
        if self.warning:
            out["warning"] = self.warning
        return out


def _ai_cost_note(settings: Settings) -> str:
    """The paid side of "ai", from this server's own price settings (Replicate first when its token is set)."""
    if settings.media_provider == "openrouter_image":
        return f"OpenRouter Images, capped at ${settings.openrouter_image_max_usd_per_job:.2f} per video"
    if settings.media_provider == "dalle":
        from video_studio.providers.openai_images import OpenAIImageProvider

        est = OpenAIImageProvider(
            "pricing",
            model=settings.openai_image_model,
            quality=settings.openai_image_quality,
        ).estimate_cost("1080x1920")
        unit = f"${est.estimated_usd:.3f}/image" if est.estimated_usd is not None else "model-dependent"
        return f"paid: OpenAI {settings.openai_image_model} ({settings.openai_image_quality}), ~{unit}"
    if settings.replicate_api_token:
        image, clip = settings.replicate_image_price_usd, settings.replicate_video_price_usd
        scenes, cap = settings.replicate_video_scenes, settings.replicate_max_usd_per_job
        note = f"paid: about ${image:.3f} per AI image"
        if scenes:
            note += f" plus ${clip:.2f} per AI clip for the first {scenes} scene{'s' if scenes != 1 else ''}"
        return f"{note}; capped at ${cap:.2f} a video"
    return f"paid: fal.ai images and clips, capped at ${settings.fal_max_usd_per_job:.2f} a video"


def visuals_catalog(settings: Settings) -> dict:
    """GET /v1/visuals: the choices, which one a job gets by default, and what each costs on this server."""
    ai = ai_visuals_available(settings)
    return {
        "default": default_visuals(settings),
        "options": [
            {
                "id": "ai",
                "name": "AI images",
                "available": ai,
                "cost_note": _ai_cost_note(settings)
                if ai
                else (
                    "OpenRouter image key required"
                    if settings.media_provider == "openrouter_image"
                    else (
                        (
                            "OpenAI API key required"
                            if not settings.openai_api_key
                            else (
                                f"OpenAI image model {settings.openai_image_model!r} is retired/unavailable; "
                                "use free stock or another AI provider"
                            )
                        )
                        if settings.media_provider == "dalle"
                        else "not configured here; jobs that ask for it use stock"
                    )
                ),
            },
            {
                "id": "stock",
                "name": "Free stock",
                "available": True,
                "cost_note": "free: Pexels/Pixabay stock footage, no paid media calls",
            },
        ],
    }


def resolve_visuals(settings: Settings, requested: str | None) -> VisualsChoice:
    """The visuals a job actually uses. "ai" on a server without an AI provider falls back to stock with a warning."""
    if requested is not None and requested not in VISUALS:
        raise ValueError(f"unknown visuals {requested!r}; choose one of {', '.join(VISUALS)}")
    if requested is None:
        return VisualsChoice(None, default_visuals(settings))
    if requested == "ai" and settings.media_provider != "openrouter_image" and not ai_visuals_available(settings):
        return VisualsChoice(
            "ai", "stock", "AI visuals are not configured on this server; free stock visuals were used instead"
        )
    return VisualsChoice(requested, requested)


_AI_MEDIA_SOURCES = frozenset(
    {
        "replicate",
        "replicate_image",
        "replicate_video",
        "fal",
        "fal_image",
        "fal_video",
        "openrouter_image",
        "ai",
        "doodle",
        "doodle-kit",
    }
)
_STOCK_MEDIA_SOURCES = frozenset({"pexels", "pexels_video", "pexels_photo", "pixabay", "procedural", "stock"})


def _classify_visual_source(source: str) -> str:
    s = (source or "").strip().lower()
    if s in _AI_MEDIA_SOURCES or s.startswith(("replicate", "fal", "openrouter_image")):
        return "ai"
    if s in _STOCK_MEDIA_SOURCES or s.startswith(("pexels", "pixabay")):
        return "stock"
    return s or "unknown"


def _load_media_provenance(job_dir: Path | None) -> list[dict]:
    if job_dir is None:
        return []
    media_path = job_dir / "media.json"
    if media_path.is_file():
        try:
            raw = json.loads(media_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return [item for item in raw if isinstance(item, dict)]
        except (OSError, ValueError):
            pass
    tl_path = job_dir / "timeline.json"
    if tl_path.is_file():
        try:
            tl = Timeline.model_validate_json(tl_path.read_text(encoding="utf-8"))
            return [
                {
                    "kind": a.kind,
                    "path": a.path,
                    "provenance": a.provenance.model_dump(exclude_none=True),
                }
                for a in tl.assets
                if a.id.startswith("visual_")
            ]
        except (OSError, ValueError):
            pass
    return []


def summarize_visuals_provenance(job_dir: Path | None, choice: VisualsChoice) -> tuple[dict, str | None]:
    """Derive honest `job.result['visuals']` from actual rendered media provenance (media.json / timeline.json)."""
    prov = choice.provenance()
    warning = choice.warning
    items = _load_media_provenance(job_dir)
    if not items:
        return prov, warning

    scenes: list[dict] = []
    ai_count = 0
    stock_count = 0
    fallback_reasons: list[str] = []
    for idx, item in enumerate(items):
        p = item.get("provenance") if isinstance(item.get("provenance"), dict) else {}
        src = str(p.get("source") or "unknown")
        bucket = _classify_visual_source(src)
        if bucket == "ai":
            ai_count += 1
        elif bucket == "stock":
            stock_count += 1
        scene_entry: dict = {"index": idx, "source": src}
        if item.get("kind"):
            scene_entry["kind"] = item["kind"]
        if p.get("fallback_from"):
            scene_entry["fallback_from"] = p["fallback_from"]
        if p.get("fallback_reason"):
            reason = str(p["fallback_reason"])
            scene_entry["fallback_reason"] = reason
            if reason not in fallback_reasons:
                fallback_reasons.append(reason)
        if p.get("qa_score") is not None:
            scene_entry["qa_score"] = p["qa_score"]
        if p.get("qa_method"):
            scene_entry["qa_method"] = p["qa_method"]
        scenes.append(scene_entry)

    if ai_count > 0 and stock_count == 0:
        actual_used = "ai"
    elif stock_count > 0 and ai_count == 0:
        actual_used = "stock"
    elif ai_count > 0 and stock_count > 0:
        actual_used = "hybrid"
    else:
        actual_used = choice.used

    prov["used"] = actual_used
    prov["scenes"] = scenes
    if fallback_reasons:
        prov["fallback_reasons"] = fallback_reasons
    if (choice.requested == "ai" or choice.used == "ai") and actual_used != "ai":
        prov["degraded"] = True
        if warning is None:
            detail = f" ({fallback_reasons[0]})" if fallback_reasons else ""
            warning = f"AI visuals fell back to {actual_used} for {stock_count}/{len(scenes)} scene(s){detail}."
            prov["warning"] = warning
    return prov, warning


def uses_director(settings: Settings) -> bool:
    """Opt-in: the director costs about 20x the one-shot pipeline per video."""
    return settings.pipeline == "director"


def build_tts_provider(
    settings: Settings,
    *,
    provider: str | None = None,
    voice: str | None = None,
    model: str | None = None,
    speed: float = 1.0,
    http_client=None,
) -> tuple[str, TTSProvider]:
    """Single canonical TTS provider factory shared by classic jobs, director, and TTSTool."""
    from video_studio.providers.fish_audio_tts import resolve_fish_voice
    from video_studio.providers.offline import EspeakTTS

    chosen_provider = provider or settings.tts_provider
    if chosen_provider == "kokoro":
        return "kokoro", _kokoro(settings, voice or settings.kokoro_voice, speed)
    if chosen_provider == "fish_audio":
        return (
            "fish_audio",
            _fish_audio(
                settings,
                resolve_fish_voice(voice, settings.fish_audio_voice),
                speed,
                model=model,
                http_client=http_client,
            ),
        )
    if chosen_provider == "deepgram":
        return "deepgram", _deepgram(settings, speed, model=model or voice, http_client=http_client)
    if chosen_provider == "openai":
        return "openai", _openai_tts(settings, voice, speed, model=model, http_client=http_client)
    if chosen_provider == "elevenlabs":
        return "elevenlabs", _elevenlabs_tts(settings, voice, speed, model=model, http_client=http_client)
    if chosen_provider == "fal":
        return "fal", _fal_tts(settings, voice, speed, model=model, http_client=http_client)
    if chosen_provider == "replicate":
        return "replicate", _replicate_tts(settings, voice, speed, model=model, http_client=http_client)
    wpm = max(80, min(450, round(ESPEAK_BASE_WPM * speed)))
    return "espeak", EspeakTTS(voice=voice or "en-us", words_per_minute=wpm)


def _tts_factory(settings: Settings):
    def make(voice: str | None, speed: float) -> TTSProvider:
        _name, prov = build_tts_provider(settings, voice=voice, speed=speed)
        return prov

    return make


def _openai_tts(
    settings: Settings,
    voice: str | None,
    speed: float,
    *,
    model: str | None = None,
    http_client=None,
) -> TTSProvider:
    from video_studio.providers.openai_tts import OpenAITTS

    api_key = settings.openai_api_key
    if not api_key and http_client is None:
        raise ProviderError("VS_OPENAI_API_KEY is not set", retryable=False)
    cleaned_voice = (voice or settings.openai_tts_voice).strip()
    if cleaned_voice.startswith("openai:"):
        cleaned_voice = cleaned_voice[len("openai:") :]
    return OpenAITTS(
        api_key or "test-key",
        voice=cleaned_voice or settings.openai_tts_voice,
        model=model or settings.openai_tts_model,
        speed=speed,
        client=http_client,
    )


def _elevenlabs_tts(
    settings: Settings,
    voice: str | None,
    speed: float,
    *,
    model: str | None = None,
    http_client=None,
) -> TTSProvider:
    from video_studio.providers.elevenlabs_tts import ElevenLabsTTS

    api_key = settings.elevenlabs_api_key
    if not api_key and http_client is None:
        raise ProviderError("VS_ELEVENLABS_API_KEY is not set", retryable=False)
    chosen = voice or settings.elevenlabs_voice_id
    if not chosen:
        raise ProviderError("VS_ELEVENLABS_VOICE_ID or explicit voice is required for elevenlabs TTS", retryable=False)
    return ElevenLabsTTS(
        api_key or "test-key",
        voice_id=chosen,
        model=model or settings.elevenlabs_tts_model,
        speed=speed,
        client=http_client,
    )


def _fal_tts(
    settings: Settings,
    voice: str | None,
    speed: float,
    *,
    model: str | None = None,
    http_client=None,
) -> TTSProvider:
    from video_studio.providers.fal import FalClient
    from video_studio.providers.hosted_tts import FAL_TTS_MODELS, FalTTS

    api_key = settings.fal_api_key
    if not api_key and http_client is None:
        raise ProviderError("VS_FAL_API_KEY is not set", retryable=False)
    cleaned_voice = voice[len("fal:") :] if isinstance(voice, str) and voice.startswith("fal:") else voice
    chosen_model = model or settings.fal_tts_model
    if model is None and cleaned_voice in FAL_TTS_MODELS:
        chosen_model = cleaned_voice
        cleaned_voice = None
    fal_client = FalClient(api_key or "test-key", client=http_client) if http_client is not None else None
    return FalTTS(api_key or "test-key", model=chosen_model, voice=cleaned_voice, speed=speed, client=fal_client)


def _replicate_tts(
    settings: Settings,
    voice: str | None,
    speed: float,
    *,
    model: str | None = None,
    http_client=None,
) -> TTSProvider:
    from video_studio.providers.hosted_tts import REPLICATE_TTS_MODELS, ReplicateTTS
    from video_studio.providers.replicate import ReplicateClient

    api_token = settings.replicate_api_token
    if not api_token and http_client is None:
        raise ProviderError("VS_REPLICATE_API_TOKEN is not set", retryable=False)
    cleaned_voice = voice[len("replicate:") :] if isinstance(voice, str) and voice.startswith("replicate:") else voice
    chosen_model = model or settings.replicate_tts_model
    if model is None and cleaned_voice in REPLICATE_TTS_MODELS:
        chosen_model = cleaned_voice
        cleaned_voice = None
    rep_client = ReplicateClient(api_token or "test-key", client=http_client) if http_client is not None else None
    return ReplicateTTS(
        api_token or "test-key", model=chosen_model, voice=cleaned_voice, speed=speed, client=rep_client
    )


# espeak's words per minute at what Kokoro calls speed 1.0, so a job's speed means the same pace on both engines.
ESPEAK_BASE_WPM = 172


def _fish_audio(
    settings: Settings,
    voice: str | None,
    speed: float,
    *,
    model: str | None = None,
    http_client=None,
) -> TTSProvider:
    from video_studio.providers.fish_audio_tts import MODELS, FishAudioTTS

    api_key = settings.fish_api_key
    if not api_key and http_client is None:
        raise ProviderError("VS_FISH_API_KEY is not set", retryable=False)
    chosen_model = model or settings.fish_audio_tts_model
    if chosen_model not in MODELS:
        raise ProviderError("fish audio: unsupported model", retryable=False)
    # Deepgram is the backup voice when its key is set. Without the key, a Fish failure ends the job plainly.
    backup = _deepgram(settings, speed) if (settings.deepgram_api_key and http_client is None) else None
    return FishAudioTTS(
        api_key or "test-key",
        voice=voice,
        model=chosen_model,
        speed=speed,
        backup=backup,
        client=http_client,
    )


def _deepgram(
    settings: Settings,
    speed: float,
    *,
    model: str | None = None,
    http_client=None,
) -> TTSProvider:
    from video_studio.providers.deepgram_tts import DeepgramTTS

    api_key = settings.deepgram_api_key
    if not api_key and http_client is None:
        raise ProviderError("VS_DEEPGRAM_API_KEY is not set", retryable=False)
    return DeepgramTTS(
        api_key or "test-key",
        model=model or settings.deepgram_tts_model,
        speed=speed,
        client=http_client,
    )


def _kokoro(settings: Settings, voice: str, speed: float) -> TTSProvider:
    import shlex

    from video_studio.providers.kokoro_proc import KokoroProcessTTS
    from video_studio.voices import language_for

    return KokoroProcessTTS(
        shlex.split(settings.kokoro_command),
        settings.kokoro_model.resolve(),
        settings.kokoro_voices.resolve(),
        voice=voice,
        speed=speed,
        lang=language_for(voice),
    )


def tts_provenance(tts: TTSProvider) -> dict:
    """What narrated a job: engine, voice and speed, recorded in narration.json and the timeline's narration asset."""
    # A Fish job that fell back to Deepgram records Deepgram: the voice that actually narrated.
    tts = getattr(tts, "active", tts)
    info: dict = {"engine": tts.name}
    voice = getattr(tts, "voice", None)
    if isinstance(voice, str):
        info["voice"] = voice
    speed = getattr(tts, "speed", None)
    if isinstance(speed, int | float) and not isinstance(speed, bool):
        info["speed"] = float(speed)
    extra = getattr(tts, "provenance_extra", None)
    if isinstance(extra, dict):
        for k, v in extra.items():
            if v is not None:
                info[k] = v
    return info


def _aligner_factory(settings: Settings):
    from importlib.util import find_spec

    if settings.director_align == "off" or find_spec("faster_whisper") is None:
        return lambda: None

    def make():
        from video_studio.align import WhisperAligner

        return _ALIGNERS.setdefault(settings.whisper_model, WhisperAligner(model_size=settings.whisper_model))

    return make


def _openrouter_image_media(settings: Settings):
    from video_studio.providers.openrouter_images import OpenRouterImageProvider

    return OpenRouterImageProvider(
        settings.openrouter_api_key,
        model=settings.openrouter_image_model,
        max_job_usd=settings.openrouter_image_max_usd_per_job,
        max_image_usd=settings.openrouter_image_max_usd_per_image,
    )


def build_director(
    settings: Settings,
    research: "Researcher | None",
    voice: str | None = None,
    visuals: str = "ai",
    *,
    doodle_media: MediaProvider | None = None,
    visual_style: object | None = None,
    quality_tier: str | None = None,
) -> "DirectorDeps":
    """Configure the director's stock, generated and offline media sources."""
    from video_studio.director.context import DirectorDeps
    from video_studio.providers.offline import ProceduralMediaProvider
    from video_studio.research.llm import OpenRouterChat
    from video_studio.visual_styles import (
        BUILTIN_VISUAL_STYLES,
        VisualStyleSpec,
        effective_fal_prices,
        normalize_style_slug,
        resolve_quality_tier,
    )

    if not settings.openrouter_api_key:
        raise ProviderError("VS_OPENROUTER_API_KEY is not set", retryable=False)
    style_spec: VisualStyleSpec | None = None
    if isinstance(visual_style, VisualStyleSpec):
        style_spec = visual_style
    elif isinstance(visual_style, str):
        style_spec = BUILTIN_VISUAL_STYLES.get(normalize_style_slug(visual_style))
    use_doodle = settings.media_provider == "doodle"
    generated_only = visuals == "ai" and settings.media_provider == "openrouter_image"
    stock = None
    if settings.pexels_api_key and not use_doodle and not generated_only:
        from video_studio.director.media import PexelsStock

        stock = PexelsStock(settings.pexels_api_key, cache_dir=settings.data_dir / "stock-cache")
    ai_images: list = []
    if generated_only:
        ai_images.append(_openrouter_image_media(settings))
    elif visuals == "ai" and settings.media_provider == "dalle":
        from video_studio.providers.openai_images import is_model_supported, retired_model_reason

        if not settings.openai_api_key:
            raise ProviderError("VS_OPENAI_API_KEY is not set", retryable=False)
        if not is_model_supported(settings.openai_image_model):
            raise ProviderError(retired_model_reason(settings.openai_image_model), retryable=False)
        from video_studio.director.media import OpenAIImages

        ai_images.append(
            OpenAIImages(
                settings.openai_api_key,
                model=settings.openai_image_model,
                quality=settings.openai_image_quality,
            )
        )
    elif visuals == "ai" and settings.media_provider in AI_MEDIA_PROVIDERS:
        fal_img = None
        if settings.fal_api_key:
            from video_studio.director.media import FalImages
            from video_studio.providers.fal import FalClient

            tier_spec = resolve_quality_tier(settings, quality_tier)
            img_price, _ = effective_fal_prices(settings, tier_spec)
            fal_img = FalImages(
                FalClient(settings.fal_api_key),
                tier_spec.image_model,
                img_price,
                status_file=settings.data_dir / "fal-status.json",
                style=style_spec,
                quality_tier=tier_spec.id if (style_spec is not None or quality_tier is not None) else None,
            )
        rep_img = None
        if settings.replicate_api_token:
            from video_studio.director.media import ReplicateImages

            rep_img = ReplicateImages(
                _replicate_client(settings), settings.replicate_image_model, settings.replicate_image_price_usd
            )
        prefer_fal = fal_img is not None and (style_spec is not None or quality_tier is not None)
        ordered = (fal_img, rep_img) if prefer_fal else (rep_img, fal_img)
        ai_images.extend(img for img in ordered if img is not None)
    images = ai_images[0] if ai_images else None
    fallback_images = None
    if (
        visuals == "ai"
        and settings.director_image_model
        and settings.media_provider not in {"procedural", "doodle", "openrouter_image", "dalle"}
    ):
        from video_studio.director.media import OpenRouterImages

        fallback_images = OpenRouterImages(settings.openrouter_api_key, settings.director_image_model)
    fallback_media: MediaProvider = ProceduralMediaProvider()
    if use_doodle:
        fallback_media = doodle_media if doodle_media is not None else _doodle_media(settings)
    return DirectorDeps(
        chat=OpenRouterChat(settings.openrouter_api_key),
        images_fallback=fallback_images,
        tts=_tts_factory(settings),
        stock=stock,
        images=images,
        images_backup=ai_images[1] if len(ai_images) > 1 else None,
        researcher=research,
        aligner=_aligner_factory(settings),
        fallback_media=None if generated_only else fallback_media,
        generated_images_only=generated_only,
        voice=voice,
    )


def build_providers(
    settings: Settings,
    template: Template | None = None,
    voice: str | None = None,
    speed: float | None = None,
    visuals: str | None = None,
    *,
    tenant_id: object | None = None,
    job_id: object | None = None,
    visual_style: object | None = None,
    quality_tier: str | None = None,
    tts_override: TTSProvider | None = None,
) -> Providers:
    """`voice`, `speed` and `visuals` are a job's choices (POST /v1/jobs); None keeps the server voice, the template
    pace and the server's visuals. `visuals="stock"` never builds a paid media provider."""
    media_budgets: list = []
    from video_studio.providers.offline import EspeakTTS, ProceduralMediaProvider

    script = build_script_provider(settings)
    used = resolve_visuals(settings, visuals).used
    if settings.media_provider == "doodle":
        media: MediaProvider = _doodle_media(settings)
    elif settings.media_provider == "pixabay":
        media = _pixabay_media(settings)
    elif settings.media_provider == "pexels":
        from video_studio.providers.pexels import PexelsMediaProvider

        if not settings.pexels_api_key:
            raise ProviderError("VS_PEXELS_API_KEY is not set", retryable=False)
        media = PexelsMediaProvider(settings.pexels_api_key, vision_scorer=_stock_vision_scorer(settings))
    elif settings.media_provider == "dalle":
        if used == "ai":
            from video_studio.providers.openai_images import (
                OpenAIImageProvider,
                is_model_supported,
                retired_model_reason,
            )

            if not settings.openai_api_key:
                raise ProviderError("VS_OPENAI_API_KEY is not set", retryable=False)
            if not is_model_supported(settings.openai_image_model):
                raise ProviderError(retired_model_reason(settings.openai_image_model), retryable=False)
            media = OpenAIImageProvider(
                settings.openai_api_key,
                model=settings.openai_image_model,
                quality=settings.openai_image_quality,
            )
        else:
            media = stock_media(settings)
    elif settings.media_provider == "openrouter_image":
        media = _openrouter_image_media(settings) if used == "ai" else stock_media(settings)
    elif settings.media_provider in AI_MEDIA_PROVIDERS:
        media = (
            _ai_media(
                settings,
                media_budgets,
                tenant_id=tenant_id,
                job_id=job_id,
                visual_style=visual_style,
                quality_tier=quality_tier,
            )
            if used == "ai"
            else stock_media(settings)
        )
    elif visuals is not None:  # an explicit choice on a procedural server still gets real stock when a key is set
        media = stock_media(settings)
    else:
        media = ProceduralMediaProvider()
    tpl = template or get_template(DEFAULT_TEMPLATE)
    wpm = tpl.tts_words_per_minute
    resolved_speed = narration_speed(tpl, speed_override=speed)
    if tts_override is not None:
        tts: TTSProvider = tts_override
    elif settings.tts_provider == "kokoro":
        # Kokoro's natural pace is about 165 wpm; templates express pace in wpm. A job's speed replaces it.
        from video_studio.voices import template_voice

        # No voice asked for: the template's voice (when installed here), else the server voice.
        tts = _kokoro(
            settings,
            voice or template_voice(settings, template),
            resolved_speed,
        )
    elif settings.tts_provider == "fish_audio":
        from video_studio.providers.fish_audio_tts import resolve_fish_voice

        tts = _fish_audio(
            settings,
            resolve_fish_voice(voice, settings.fish_audio_voice),
            resolved_speed,
        )
    elif settings.tts_provider == "deepgram":
        if voice is not None:  # Deepgram voices are Aura model names, not the caller's voice ids
            log.warning("voice %s ignored: the server narrates with deepgram", voice)
        tts = _deepgram(settings, resolved_speed)
    elif settings.tts_provider == "openai":
        tts = _openai_tts(settings, voice, resolved_speed)
    elif settings.tts_provider == "elevenlabs":
        tts = _elevenlabs_tts(settings, voice, resolved_speed)
    elif settings.tts_provider == "fal":
        tts = _fal_tts(settings, voice, resolved_speed)
    elif settings.tts_provider == "replicate":
        tts = _replicate_tts(settings, voice, resolved_speed)
    else:
        if voice is not None:  # the API refuses this; a server switched to espeak after the job was queued gets here
            log.warning("voice %s ignored: the server narrates with %s", voice, settings.tts_provider)
        tts = EspeakTTS(words_per_minute=round(ESPEAK_BASE_WPM * speed) if speed is not None else wpm)
    from video_studio.research import from_settings

    research = from_settings(settings, tenant_id=tenant_id, job_id=job_id)
    director = None
    if uses_director(settings):
        if settings.media_provider == "doodle":
            director = build_director(
                settings,
                research,
                voice,
                used,
                doodle_media=media,
                visual_style=visual_style,
                quality_tier=quality_tier,
            )
        else:
            director = build_director(
                settings, research, voice, used, visual_style=visual_style, quality_tier=quality_tier
            )
    return Providers(
        script=script, media=media, tts=tts, research=research, director=director, media_budgets=tuple(media_budgets)
    )


def build_script_provider(settings: Settings) -> ScriptProvider:
    """The script writer the server is configured with (VS_SCRIPT_PROVIDER)."""
    from video_studio.providers.offline import DeterministicScriptProvider

    if settings.script_provider == "openrouter":
        from video_studio.providers.openrouter_script import OpenRouterScriptProvider

        if not settings.openrouter_api_key:
            raise ProviderError("VS_OPENROUTER_API_KEY is not set", retryable=False)
        return OpenRouterScriptProvider(settings.openrouter_api_key, settings.openrouter_model)
    if settings.script_provider == "openai_compatible":
        return _openai_compatible_script(settings)
    return DeterministicScriptProvider()


def _openai_compatible_script(settings: Settings) -> ScriptProvider:
    from urllib.parse import urlsplit

    from video_studio.providers.openrouter_script import OpenRouterScriptProvider

    if not settings.llm_base_url or not settings.llm_model:
        raise ProviderError("VS_LLM_BASE_URL and VS_LLM_MODEL must be set for openai_compatible", retryable=False)
    host = urlsplit(settings.llm_base_url).hostname or "llm"
    return OpenRouterScriptProvider(
        settings.llm_api_key, settings.llm_model, base_url=settings.llm_base_url, name="openai_compatible", label=host
    )


def _doodle_media(settings: Settings) -> MediaProvider:
    from video_studio.illustrate.character import default_sheet, lock_episode
    from video_studio.illustrate.provider import SvgKitMediaProvider

    path = settings.doodle_scenes_file
    if path is None:
        raise ProviderError("VS_DOODLE_SCENES_FILE is required for doodle media", retryable=False)
    try:
        scenes = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProviderError("VS_DOODLE_SCENES_FILE must be a readable JSON file", retryable=False) from exc
    if not isinstance(scenes, dict) or not scenes or not all(isinstance(fragment, str) for fragment in scenes.values()):
        raise ProviderError("VS_DOODLE_SCENES_FILE must map scene IDs to SVG fragment strings", retryable=False)
    # One structural character sheet for the entire pre-written episode. Reject
    # inconsistent or unsafe scenes before the director can spend on writing or TTS.
    sheet = default_sheet()
    report = lock_episode(scenes, sheet)
    for scene_id, result in report.scenes.items():
        if not result.passed:
            raise ProviderError(f"character lock: scene {scene_id!r}: {result.violations[0]}", retryable=False)
    return SvgKitMediaProvider(scenes, sheet=sheet)


def _stock_vision_scorer(settings: Settings):
    """Build a Vision QA scorer over the existing OpenRouter vision model when configured (no new provider)."""
    if not settings.openrouter_api_key or not settings.director_vision_model:
        return None
    from video_studio.research.llm import OpenRouterChat
    from video_studio.stock_qa import make_openrouter_vision_scorer

    return make_openrouter_vision_scorer(OpenRouterChat(settings.openrouter_api_key), settings.director_vision_model)


def _pixabay_media(settings: Settings) -> MediaProvider:
    """Pixabay stock video; a miss falls back to Pexels when that key is set too."""
    from video_studio.providers.pixabay import PixabayMediaProvider

    if not settings.pixabay_api_key:
        raise ProviderError("VS_PIXABAY_API_KEY is not set", retryable=False)
    scorer = _stock_vision_scorer(settings)
    media: MediaProvider = PixabayMediaProvider(settings.pixabay_api_key, vision_scorer=scorer)
    if settings.pexels_api_key:
        from video_studio.providers.budget import FallbackMediaProvider
        from video_studio.providers.pexels import PexelsMediaProvider

        media = FallbackMediaProvider(media, PexelsMediaProvider(settings.pexels_api_key, vision_scorer=scorer))
    return media


def stock_media(settings: Settings) -> MediaProvider:
    """Free visuals only: Pixabay (then Pexels) or Pexels when a key is set, else procedural. No paid provider."""
    from video_studio.providers.offline import ProceduralMediaProvider

    if settings.pixabay_api_key:
        return _pixabay_media(settings)
    if settings.pexels_api_key:
        from video_studio.providers.pexels import PexelsMediaProvider

        return PexelsMediaProvider(settings.pexels_api_key, vision_scorer=_stock_vision_scorer(settings))
    return ProceduralMediaProvider()


def _replicate_client(settings: Settings):
    from video_studio.providers.replicate import ReplicateClient

    return ReplicateClient(
        settings.replicate_api_token,
        timeout_s=settings.replicate_timeout_s,
        status_file=settings.data_dir / "replicate-status.json",
    )


def _ai_media(
    settings: Settings,
    budgets: list | None = None,
    *,
    tenant_id: object | None = None,
    job_id: object | None = None,
    visual_style: object | None = None,
    quality_tier: str | None = None,
) -> MediaProvider:
    """AI visuals for the one-shot pipeline: Replicate first (or fal first when a per-job visual_style or
    quality_tier is requested), then free stock. Each paid provider has its own per-job USD budget (DB-backed
    when tenant_id is supplied); a failure or exhausted budget degrades cleanly."""
    from video_studio.providers.budget import CostBudget, FallbackMediaProvider
    from video_studio.providers.offline import ProceduralMediaProvider
    from video_studio.visual_styles import (
        BUILTIN_VISUAL_STYLES,
        VisualStyleSpec,
        effective_fal_prices,
        normalize_style_slug,
        resolve_quality_tier,
    )

    if not settings.replicate_api_token and not settings.fal_api_key:
        raise ProviderError("VS_REPLICATE_API_TOKEN (or VS_FAL_API_KEY) is not set", retryable=False)
    style_spec: VisualStyleSpec | None = None
    if isinstance(visual_style, VisualStyleSpec):
        style_spec = visual_style
    elif isinstance(visual_style, str):
        style_spec = BUILTIN_VISUAL_STYLES.get(normalize_style_slug(visual_style))
    # (image provider, video provider factory taking its fallback) per paid tier, primary first.
    replicate_tier: tuple[MediaProvider, Callable[[MediaProvider], MediaProvider] | None] | None = None
    fal_tier: tuple[MediaProvider, Callable[[MediaProvider], MediaProvider] | None] | None = None
    if settings.replicate_api_token:
        from video_studio.providers.replicate import ReplicateImageProvider, ReplicateVideoProvider

        # One budget per job: build_providers runs once per pipeline run.
        r_client = _replicate_client(settings)
        r_budget = CostBudget.for_job(
            settings,
            settings.replicate_max_usd_per_job,
            tenant_id=tenant_id,  # type: ignore[arg-type]
            job_id=job_id,  # type: ignore[arg-type]
            provider="replicate",
            model=settings.replicate_image_model,
        )
        if budgets is not None:
            budgets.append(r_budget)
        r_image = ReplicateImageProvider(
            r_client, r_budget, settings.replicate_image_model, settings.replicate_image_price_usd
        )
        r_video = (
            partial(
                ReplicateVideoProvider,
                r_client,
                r_budget,
                r_image,
                video_scenes=settings.replicate_video_scenes,
                model=settings.replicate_video_model,
                price_per_video=settings.replicate_video_price_usd,
                mode=settings.replicate_video_input,
            )
            if settings.replicate_video_scenes
            else None
        )
        replicate_tier = (r_image, r_video)
    if settings.fal_api_key:
        from video_studio.providers.fal import FalClient, FalImageProvider, FalVideoProvider

        tier_spec = resolve_quality_tier(settings, quality_tier)
        img_price, vid_price = effective_fal_prices(settings, tier_spec)
        f_client = FalClient(settings.fal_api_key)
        f_budget = CostBudget.for_job(
            settings,
            tier_spec.max_usd_per_job,
            tenant_id=tenant_id,  # type: ignore[arg-type]
            job_id=job_id,  # type: ignore[arg-type]
            provider="fal",
            model=tier_spec.image_model,
        )
        if budgets is not None:
            budgets.append(f_budget)
        f_image = FalImageProvider(
            f_client,
            f_budget,
            tier_spec.image_model,
            img_price,
            style=style_spec,
            quality_tier=tier_spec.id,
        )
        f_video = (
            partial(
                FalVideoProvider,
                f_client,
                f_budget,
                video_scenes=settings.fal_video_scenes,
                model=tier_spec.video_model,
                price_per_video=vid_price,
                style=style_spec,
                quality_tier=tier_spec.id,
            )
            if settings.fal_video_scenes
            else None
        )
        fal_tier = (f_image, f_video)
    prefer_fal = fal_tier is not None and (style_spec is not None or quality_tier is not None)
    ordered = (fal_tier, replicate_tier) if prefer_fal else (replicate_tier, fal_tier)
    tiers: list[tuple[MediaProvider, Callable[[MediaProvider], MediaProvider] | None]] = [
        t for t in ordered if t is not None
    ]
    if settings.pexels_api_key:
        from video_studio.providers.pexels import PexelsMediaProvider

        images: MediaProvider = PexelsMediaProvider(
            settings.pexels_api_key, vision_scorer=_stock_vision_scorer(settings)
        )
    else:
        images = ProceduralMediaProvider()
    for image, _video in reversed(tiers):
        images = FallbackMediaProvider(image, images)
    media: MediaProvider = images
    for _image, video in reversed(tiers):
        if video is not None:  # clips for the first scenes; a failed clip tries the next tier, then a still
            media = FallbackMediaProvider(video(images), media)
    return media


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json(path: Path, data: object) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(tmp, path)


SHORT_MAX_SHOT_MS = 3500
SHORT_TARGET_SHOT_MS = 2700
SHORT_MIN_SHOT_MS = 1500
_SHORT_SUBSHOT_MOTIONS = ("zoom_in", "push_in", "zoom_out", "pan_right", "pull_out", "pan_left")


def _split_scene_for_shorts(
    asset_id: str,
    start_ms: int,
    duration_ms: int,
    base_motion: str,
    scene_index: int,
) -> list[VisualClip]:
    """Split a long (>3.5 s) vertical-short scene into 2.0-3.5 s sub-shots with alternating dynamic motion."""
    if duration_ms <= SHORT_MAX_SHOT_MS:
        return [VisualClip(asset_id=asset_id, start_ms=start_ms, duration_ms=duration_ms, motion=base_motion)]
    n_sub = max(2, round(duration_ms / SHORT_TARGET_SHOT_MS))
    while duration_ms / n_sub > SHORT_MAX_SHOT_MS:
        n_sub += 1
    while n_sub > 1 and duration_ms / n_sub < SHORT_MIN_SHOT_MS:
        n_sub -= 1
    if n_sub <= 1:
        return [VisualClip(asset_id=asset_id, start_ms=start_ms, duration_ms=duration_ms, motion=base_motion)]

    clips: list[VisualClip] = []
    prev_motion: str | None = None
    for k in range(n_sub):
        seg_start = start_ms + (duration_ms * k) // n_sub
        seg_end = start_ms + (duration_ms * (k + 1)) // n_sub if k + 1 < n_sub else start_ms + duration_ms
        if k == 0 and base_motion != "none":
            motion = base_motion
        else:
            motion = _SHORT_SUBSHOT_MOTIONS[(scene_index + k) % len(_SHORT_SUBSHOT_MOTIONS)]
            if motion == prev_motion:
                motion = _SHORT_SUBSHOT_MOTIONS[(scene_index + k + 1) % len(_SHORT_SUBSHOT_MOTIONS)]
        clips.append(VisualClip(asset_id=asset_id, start_ms=seg_start, duration_ms=seg_end - seg_start, motion=motion))
        prev_motion = motion
    return clips


def _preserves_authored_scenes(script: Script, narrator: dict | None = None) -> bool:
    """True when the user authored scene boundaries, markup notes/breaks, or uploaded a voiceover.

    SOTA short-form pacing (sub-shot splitting and brisk inter-sentence gaps) applies only where the
    pipeline chooses visuals and pacing itself, never re-splitting user-authored structure.
    """
    if script.user_authored:
        return True
    if narrator and narrator.get("engine") == "voiceover":
        return True
    return script.notes is not None or script.pauses_ms is not None or script.lead_ms > 0


def plan_timeline(
    script: Script,
    media: list[dict],
    narration_rel: str,
    narration_sha: str,
    spans: list[tuple[int, int]],
    width: int | None = None,
    height: int | None = None,
    template: Template | None = None,
    cues: list[Cue] | None = None,
    effects: Effects | None = None,
    cuts: list[CutFx] | None = None,
    narrator: dict | None = None,
) -> Timeline:
    """Pure function: one visual per scene (auto-generated 9:16 shorts split long scenes into 2-3.5 s sub-shots,
    while user-authored scripts and uploaded voiceovers keep exact scene boundaries), visuals tile the timeline
    and cut where a scene starts speaking, captions follow speech (none during a <break>)."""
    firsts = scene_starts(script)
    if len(spans) != len(script.sentences) or len(media) != len(firsts):
        raise ValueError("script, media and narration spans must align")
    template = template or get_template(DEFAULT_TEMPLATE)
    tl_width = template.canvas[0] if width is None else width
    tl_height = template.canvas[1] if height is None else height
    short_form = (
        tl_height > tl_width
        and template.director_max_narration_s is None
        and not _preserves_authored_scenes(script, narrator)
    )
    narration_ms = narration_end_ms(script, spans)
    duration = narration_ms + template.tail_ms
    assets = [
        Asset(
            id="narration",
            kind="audio",
            path=narration_rel,
            sha256=narration_sha,
            provenance={"source": "tts", "license": "generated", **(narrator or {})},
        )
    ]
    items: list = [AudioClip(asset_id="narration", start_ms=0, duration_ms=narration_ms)]
    for i, (m, first) in enumerate(zip(media, firsts, strict=True)):
        aid = f"visual_{i:02d}"
        assets.append(Asset(id=aid, kind=m["kind"], path=m["path"], sha256=m["sha256"], provenance=m["provenance"]))
        v_start = 0 if i == 0 else spans[first][0]
        v_end = spans[firsts[i + 1]][0] if i + 1 < len(firsts) else duration
        base_motion = template.motion_pattern[i % len(template.motion_pattern)]
        if short_form:
            items.extend(_split_scene_for_shorts(aid, v_start, v_end - v_start, base_motion, i))
        else:
            items.append(VisualClip(asset_id=aid, start_ms=v_start, duration_ms=v_end - v_start, motion=base_motion))
    if cues is None:
        cues = []
        for idx, (sentence, (start, dur)) in enumerate(zip(script.sentences, spans, strict=True)):
            caption_text = sentence
            if (
                script.speakers is not None
                and script.speaker_voices is not None
                and script.show_speaker_labels
                and idx < len(script.speakers)
            ):
                spk_info = script.speaker_voices.get(script.speakers[idx])
                if spk_info and spk_info.get("name"):
                    caption_text = f"{spk_info['name']}: {sentence}"
            cues.extend(cues_for_sentence(caption_text, start, dur, template.words_per_caption))
        cues = merge_short(cues)
    for c in cues:
        words = [CaptionWord(text=t, start_ms=a, end_ms=b) for t, a, b in c.words] if c.words else None
        items.append(Caption(text=c.text, start_ms=c.start_ms, duration_ms=c.duration_ms, words=words))
    return Timeline(
        width=template.canvas[0] if width is None else width,
        height=template.canvas[1] if height is None else height,
        duration_ms=duration,
        assets=assets,
        items=items,
        caption_style=template.caption_style,
        effects=effects,
        cuts=cuts or [],
    )


def with_caption_choice(tl: Timeline, job_dir: Path, choice: CaptionChoice) -> Timeline:
    """Apply a job's caption options: a caption preset and/or the tenant's font (copied into the job)."""
    import shutil

    update: dict = {}
    if choice.style is not None:
        update["caption_preset"] = CaptionPreset(style=choice.style, emoji=choice.emoji)
    if choice.font_file is not None and choice.font_id and choice.font_sha256:
        if choice.font_file.is_file():
            rel = Path("fonts") / f"{choice.font_id}{choice.font_file.suffix.lower()}"
            (job_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(choice.font_file, job_dir / rel)
            update["caption_font"] = CaptionFont(
                id=choice.font_id, name=choice.font_name or choice.font_id, path=str(rel), sha256=choice.font_sha256
            )
        else:
            log.warning("caption font %s is missing; captions use the default font", choice.font_id)
    return tl.model_copy(update=update) if update else tl


def scene_starts(script: Script) -> list[int]:
    """Index of the first sentence of each scene."""
    scene_of = script.scene_of()
    return [i for i, k in enumerate(scene_of) if i == 0 or k != scene_of[i - 1]]


@dataclass(frozen=True)
class SceneMediaQuery:
    direction: str
    search: str

    def fetch(self, provider: MediaProvider, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        from video_studio.providers.pexels import PexelsMediaProvider
        from video_studio.providers.pixabay import PixabayMediaProvider

        def request(leaf: MediaProvider) -> MediaResult:
            generated = leaf.name in {
                "fal_image",
                "fal_video",
                "replicate_image",
                "replicate_video",
                "openrouter_image",
            }
            if isinstance(leaf, (PexelsMediaProvider, PixabayMediaProvider)):
                return leaf.fetch(self.search, index, out_dir, width, height, description=self.direction)
            return leaf.fetch(self.direction if generated else self.search, index, out_dir, width, height)

        return provider.fetch_with(request) if isinstance(provider, FallbackMediaProvider) else request(provider)


def scene_media_queries(script: Script) -> list[SceneMediaQuery]:
    """Keep each scene's generation direction alongside concise search terms used by stock providers."""
    from video_studio.stock_qa import extract_stock_query

    starts = scene_starts(script)
    if not starts:
        return []
    ends = [*starts[1:], len(script.sentences)]
    terms = script.search_terms or [script.title]
    notes = script.notes or []
    queries = []
    for index, (start, end) in enumerate(zip(starts, ends, strict=True)):
        note = notes[index] if index < len(notes) and notes[index].strip() else ""
        direction = note or " ".join(script.sentences[start:end])
        stock_search = extract_stock_query(note) if note else terms[index % len(terms)]
        queries.append(SceneMediaQuery(direction, stock_search or terms[index % len(terms)]))
    return queries


def narration_end_ms(script: Script, spans: list[tuple[int, int]]) -> int:
    """End of the narration, including silence from a <break> after the last sentence."""
    return spans[-1][0] + spans[-1][1] + script.pauses()[len(spans) - 1]


def plan_job_effects(
    template: Template | None,
    settings: Settings,
    seed: str,
    spans: list[tuple[int, int]],
    script: Script | None = None,
    look: Look | None = None,
    *,
    cuts_ms: list[int] | None = None,
) -> Effects | None:
    """The template's effects (adjusted by the job's `look`) for this job.

    When VS_EFFECTS_DIR or pack audio assets are missing, falls back to the bundled CC0 music bed and transition
    SFX (with ducking under narration) instead of a dry voice-only mix. Plain xfade transitions still cover scene
    cuts when pack visual transitions are absent (see plan_cuts).
    """
    template = template or get_template(DEFAULT_TEMPLATE)
    spec, _ = resolve_look(template, look)
    if spec is None:
        return None
    script = script or Script(title="", sentences=[""] * len(spans))
    duration = narration_end_ms(script, spans) + template.tail_ms
    cuts = list(cuts_ms) if cuts_ms is not None else [spans[i][0] for i in scene_starts(script)[1:]]
    if settings.effects_dir is None:
        log.warning("effects: VS_EFFECTS_DIR is not set; rendering %s with plain transitions", template.id)
        return plan_bundled_audio_effects(spec, seed, cuts, duration)
    library = load_library(settings.effects_dir)
    planned = plan_effects(spec, library, seed, cuts, duration)
    return supplement_missing_audio_effects(planned, spec, seed, cuts, duration)


def plan_cuts(template: Template | None, look: Look | None, effects: Effects | None, cuts_ms: list[int]) -> list[CutFx]:
    """Plain xfade transitions on every scene cut, unless the pack's transitions cover the cuts or the job asked
    for hard cuts. Needs no effects pack, so a video always gets transitions."""
    _, name = resolve_look(template or get_template(DEFAULT_TEMPLATE), look)
    if name is None:
        return []
    return [
        CutFx(at_ms=cut, name=name) for cut in cuts_ms if cut > 0 and (effects is None or not effects.covers_cut(cut))
    ]


def pack_warning(template: Template | None, look: Look | None, effects: Effects | None) -> str | None:
    """A user-facing warning when the job asked for the effects pack and got none of it (or only bundled audio)."""
    spec, _ = resolve_look(template or get_template(DEFAULT_TEMPLATE), look)
    if spec is None:
        return None
    if effects is not None:
        bundled_only = bool(effects.assets) and all(a.provenance.source == BUNDLED_AUDIO_SOURCE for a in effects.assets)
        if not bundled_only:
            return None
    return "The effects pack was not available, so this video has plain transitions and no film effects."


_ALIGNERS: dict[str, object] = {}


def _aligned_cues(
    job_dir: Path,
    narration: Path,
    script: Script,
    spans: list,
    settings: Settings,
    template: Template | None,
    *,
    force_reference: bool = True,
) -> list[Cue]:
    """Word-timed cues from the narration audio; recognised words are cached in words.json for resumes.

    For scripted TTS narration (`force_reference=True`), ASR word timestamps are forced-aligned onto the
    ground-truth script tokens so captions never carry ASR spelling errors (e.g. "open -trust" vs "open truss").
    """
    from video_studio.align import WhisperAligner, Word, align_cues

    words_path = job_dir / "words.json"
    if words_path.exists():
        words = [Word(**w) for w in json.loads(words_path.read_text())]
    else:
        aligner = _ALIGNERS.setdefault(settings.whisper_model, WhisperAligner(model_size=settings.whisper_model))
        if force_reference and isinstance(aligner, WhisperAligner):
            words = aligner.words(narration, initial_prompt=" ".join(script.sentences)[:400])
        else:
            words = aligner.words(narration)
        _write_json(words_path, [w.__dict__ for w in words])
    bounds = [(start, start + dur) for start, dur in spans]
    max_words = (template or get_template(DEFAULT_TEMPLATE)).words_per_caption
    return align_cues(script.sentences, bounds, words, max_words, force_reference=force_reference)


# Scripts the research stage can never fact-check: the user's own text, and LLMs other than OpenRouter (research
# runs on OpenRouter). Medical ones are refused even when research is not configured, unless it is turned off.
_UNCHECKABLE_SCRIPTS = frozenset({"custom", "openai_compatible"})


def _refuse_unchecked_medical(s: Script, providers: Providers, settings: Settings) -> None:
    unchecked = providers.script.name in _UNCHECKABLE_SCRIPTS and settings.research != "off"
    if providers.research is None and not unchecked:
        return
    from video_studio.research import unresearched_medical

    why = unresearched_medical([s.title, *s.sentences, *s.search_terms])
    if not why:
        return
    if providers.script.name == "custom":
        raise ProviderError(
            f"This script is about a medical subject ({why}). Scripts you write are not fact-checked, so medical "
            "scripts are refused. Give a topic instead and the script is researched for you.",
            retryable=False,
        )
    if providers.script.name == "openai_compatible":
        raise ProviderError(
            f"This video is about a medical subject ({why}). Medical scripts are fact-checked only when "
            "VS_SCRIPT_PROVIDER=openrouter, so this one is refused.",
            retryable=False,
        )
    raise ProviderError(
        f"This video turned out to be about a medical subject ({why}), but its topic did not look "
        "medical, so it was not fact-checked. Name the substance or condition in the topic.",
        retryable=False,
    )


def _refuse_unchecked_voiceover(s: Script, settings: Settings) -> None:
    """A voiceover is the user's own words, which research cannot fact-check, so a medical one is refused."""
    if settings.research == "off":
        return
    from video_studio.research import unresearched_medical

    why = unresearched_medical([s.title, *s.sentences])
    if why:
        raise ProviderError(
            f"This voiceover is about a medical subject ({why}). Voiceovers are not fact-checked, so medical "
            "ones are refused. Give a topic without a voiceover instead and the script is researched for you.",
            retryable=False,
        )


def _research(
    topic: str,
    research_path: Path,
    researcher: "Researcher",
    note: Callable[[str], None],
    *,
    domain: str | None = None,
    extra_sources: tuple = (),
):
    """Decide whether the topic needs research and, if so, build and store the fact sheet."""
    budget = researcher.budget()
    note("identifying subject")
    decision = researcher.decide(topic, budget, domain=domain)  # type: ignore[arg-type]
    if not decision.active:
        return None, budget
    note("fetching evidence")
    sheet = researcher.fact_sheet(
        topic,
        decision.entities,
        budget,
        domain=domain,  # type: ignore[arg-type]
        extra_sources=extra_sources,
    )
    _write_json(research_path, sheet.model_dump(mode="json"))
    return sheet, budget


def _researched_script(
    topic,
    job_dir: Path,
    sheet,
    researcher: "Researcher",
    budget,
    provider: str,
    *,
    outline=None,
    rubric_threshold: float | None = None,
) -> None:
    from video_studio.research import GuardrailBlocked
    from video_studio.research.script import script_json

    budget = budget or researcher.budget(sheet.usage)
    try:
        result = researcher.script(topic, sheet, budget, outline=outline, rubric_threshold=rubric_threshold)
    except GuardrailBlocked as exc:
        _write_json(job_dir / "verification.json", {**exc.report, "usage": budget.report()})
        raise
    _write_json(job_dir / "verification.json", {**result.report, "usage": budget.report()})
    _write_json(job_dir / "script.json", script_json(result.script, provider, sheet=sheet))


def _with_research_cards(tl: Timeline, job_dir: Path, sheet, title: str, claim_ids: list[list[str]]) -> Timeline:
    from video_studio.research.cards import add_research_cards, cited_sources, description

    sources = cited_sources(sheet, claim_ids)
    (job_dir / "description.txt").write_text(description(title, sheet, sources))
    return add_research_cards(tl, sources, domain=sheet.domain)


def _check_truncated(sheet, sentences: list[str], claim_ids: list[list[str]]) -> None:
    """A plan-length cut must not drop what the guardrails required (e.g. the regulatory sentence or attribution)."""
    from video_studio.research.rules import check_script

    attributions = {c.id: sheet.claim_attribution(c.id) for c in sheet.claims}
    problems = check_script(
        list(zip(sentences, claim_ids, strict=True)),
        sheet.claim_map(),
        sheet.required_claims(),
        domain=sheet.domain,
        claim_attributions=attributions,
    )
    if problems:
        kind_label = "medical" if sheet.domain == "medical" else "researched"
        raise ProviderError(
            f"This {kind_label} video does not fit your plan's maximum length without dropping required information "
            f"({problems[0].describe()}). Try a narrower topic or a plan with longer videos.",
            retryable=False,
        )


def _research_summary(job_dir: Path, sheet) -> dict:
    verification = job_dir / "verification.json"
    usage = json.loads(verification.read_text()).get("usage", []) if verification.exists() else sheet.usage
    return {
        "claims": len(sheet.claims),
        "sources": len(sheet.sources),
        "cost_usd": round(sum(u["cost_usd"] for u in usage), 6),
    }


def _truncated(script: Script, n: int) -> Script:
    """The first n sentences, with their scenes, pauses, speakers and the notes of the scenes that remain."""
    scenes = script.scenes[:n] if script.scenes is not None else None
    notes = script.notes[: scenes[-1] + 1] if script.notes is not None and scenes else script.notes
    speakers = script.speakers[:n] if script.speakers is not None else None
    return replace(
        script,
        sentences=script.sentences[:n],
        scenes=scenes,
        pauses_ms=script.pauses_ms[:n] if script.pauses_ms is not None else None,
        notes=notes,
        speakers=speakers,
    )


def _library_object_store(settings: Settings):
    if settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings

        return from_settings(settings)
    return None


def _stage_library_scenes(
    settings: Settings,
    tenant_id: object,
    job_dir: Path,
    scene_media_ids: list[str],
    scene_count: int,
    report: Callable[[str, float, str], None],
) -> list[dict]:
    from video_studio import media_library as ml

    store = _library_object_store(settings)
    media: list[dict] = []
    for i in range(scene_count):
        report("media", i / max(1, scene_count), f"library visual {i + 1}/{scene_count}")
        mid = scene_media_ids[i % len(scene_media_ids)]
        try:
            asset, _clip = ml.stage_library_scene_asset(
                settings.data_dir,
                tenant_id=tenant_id,  # type: ignore[arg-type]
                media_id=mid,
                job_dir=job_dir,
                start_ms=0,
                duration_ms=1000,
                asset_id=f"visual_{i:02d}",
                object_store=store,
            )
        except ml.MediaLibraryError as exc:
            raise RenderError(str(exc)) from exc
        media.append(
            {
                "path": asset.path,
                "kind": asset.kind,
                "sha256": asset.sha256,
                "provenance": asset.provenance.model_dump(exclude_none=True),
            }
        )
    return media


def _stage_character_scenes(
    settings: Settings,
    tenant_id: object,
    job_dir: Path,
    character_id: str,
    scene_count: int,
    report: Callable[[str, float, str], None],
) -> list[dict]:
    from video_studio import characters as ch

    try:
        staged = ch.stage_character_scenes(
            ch.characters_root(settings.data_dir),
            tenant_id,  # type: ignore[arg-type]
            character_id,
            job_dir / "media",
            scene_count,
        )
    except ch.CharacterError as exc:
        raise RenderError(str(exc)) from exc
    media: list[dict] = []
    for i, r in enumerate(staged):
        report("media", i / max(1, len(staged)), f"character visual {i + 1}/{len(staged)}")
        media.append(
            {
                "path": str(r.path.relative_to(job_dir)),
                "kind": r.kind,
                "sha256": _sha256(r.path),
                "provenance": r.provenance.model_dump(exclude_none=True),
            }
        )
    return media


def _merge_library_effects(
    effects: Effects | None,
    settings: Settings,
    tenant_id: object,
    job_dir: Path,
    canvas: tuple[int, int],
    seed: str,
    library_media: dict,
) -> Effects | None:
    import shutil

    from video_studio import media_library as ml

    logo_id = library_media.get("logo_media_id")
    music_id = library_media.get("music_media_id")
    if not logo_id and not music_id:
        return effects

    store = _library_object_store(settings)
    fx_assets: list = []
    overlays: list = []
    music_fx = effects.music if effects is not None else None
    replaced_music_id = effects.music.asset_id if (effects is not None and effects.music and music_id) else None

    if effects is not None:
        pack_root = Path(settings.effects_dir) if settings.effects_dir is not None else None
        for existing_asset in effects.assets:
            if existing_asset.id == replaced_music_id:
                continue
            if existing_asset.provenance.source == BUNDLED_AUDIO_SOURCE:
                fx_assets.append(existing_asset)
                continue
            if pack_root is not None:
                src = pack_root / existing_asset.path
                dst = job_dir / existing_asset.path
                if src.is_file() and not src.is_symlink():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if not dst.exists():
                        shutil.copyfile(src, dst)
                    fx_assets.append(existing_asset)
        overlays.extend(effects.overlays)

    try:
        if logo_id:
            logo_asset, logo_overlay = ml.stage_library_logo_overlay(
                settings.data_dir,
                tenant_id=tenant_id,  # type: ignore[arg-type]
                media_id=logo_id,
                job_dir=job_dir,
                canvas_width=canvas[0],
                canvas_height=canvas[1],
                corner=library_media.get("logo_corner") or "top-right",
                object_store=store,
            )
            fx_assets.append(logo_asset)
            overlays.append(logo_overlay)
        if music_id:
            music_asset, music_fx = ml.stage_library_music_bed(
                settings.data_dir,
                tenant_id=tenant_id,  # type: ignore[arg-type]
                media_id=music_id,
                job_dir=job_dir,
                offset_ms=0,
                gain_db=float(library_media.get("music_gain_db", -18.0)),
                duck=bool(library_media.get("music_duck", True)),
                object_store=store,
            )
            fx_assets.append(music_asset)
    except ml.MediaLibraryError as exc:
        raise RenderError(str(exc)) from exc

    if effects is not None:
        return Effects(
            seed=effects.seed,
            assets=fx_assets,
            transitions=list(effects.transitions),
            overlays=overlays,
            sfx=list(effects.sfx),
            music=music_fx,
            lut=effects.lut,
            caption_font=effects.caption_font,
        )
    return Effects(seed=seed, assets=fx_assets, overlays=overlays, music=music_fx)


def _effects_root_for(tl: Timeline, job_dir: Path, settings: Settings) -> Path | None:
    if tl.effects is not None and any(
        (a.provenance is not None and a.provenance.source == "tenant-media-library") or (job_dir / a.path).is_file()
        for a in tl.effects.assets
    ):
        return job_dir
    return settings.effects_dir


def run_pipeline(
    topic: str,
    job_dir: Path,
    providers: Providers,
    settings: Settings,
    on_stage: Callable[[str], None] = lambda _s: None,
    is_cancelled: Callable[[], bool] = lambda: False,
    on_progress: Callable[[float, str], None] = lambda _f, _d: None,
    template: Template | None = None,
    max_duration_ms: int | None = None,
    seed: str | None = None,
    look: Look | None = None,
    captions: CaptionChoice | None = None,
    voiceover: "Voiceover | None" = None,
    transcribe: "Transcribe | None" = None,
    style_bible: dict | None = None,
    *,
    tenant_id: object | None = None,
    job_id: object | None = None,
    library_media: dict | None = None,
    brand_kit_id: object | None = None,
    speaker_tts_factory: Callable[[str, float], TTSProvider] | None = None,
    character_id: object | None = None,
    character_identity_hash: str | None = None,
    research_outline: dict | None = None,
    extra_research_sources: tuple = (),
    research_domain: str | None = None,
    research_rubric_threshold: float | None = None,
) -> dict:
    """Run (or resume) every stage. `seed` picks this job's effects; it defaults to the job directory name
    (the job id), so a job keeps its look across retries while different jobs vary. `look` holds the job's
    transition and effects options (default: the template's own).

    With `voiceover` the uploaded recording is the narration: its words (Whisper, or `transcribe` in tests) become
    the script, one scene per sentence, and time the captions. Research, TTS and the director do not run."""
    job_dir.mkdir(parents=True, exist_ok=True)
    # Edit and export jobs arrive with a finished timeline and no director state: they only re-render (below).
    derived = (job_dir / "timeline.json").exists() and not (job_dir / "director").exists()
    if providers.director is not None and not derived and voiceover is None:
        from video_studio.director.runner import Cancelled as DirectorCancelled
        from video_studio.director.runner import run_director

        try:
            return run_director(
                topic,
                job_dir,
                providers.director,
                settings,
                template=template,
                max_duration_ms=max_duration_ms,
                seed=seed,
                on_stage=on_stage,
                is_cancelled=is_cancelled,
                on_progress=on_progress,
                style_bible=style_bible,
                tenant_id=tenant_id,  # type: ignore[arg-type]
                job_id=job_id,  # type: ignore[arg-type]
                look=look,
                captions=captions,
                library_media=library_media,
                brand_kit_id=brand_kit_id,
                character_id=character_id,
                character_identity_hash=character_identity_hash,
            )
        except DirectorCancelled as exc:
            raise Cancelled(str(exc)) from exc
    done_before = {s: sum(STAGE_WEIGHTS[x] for x in STAGES[: STAGES.index(s)]) for s in STAGES}

    def report(stage: str, fraction: float, detail: str) -> None:
        on_progress(round(done_before[stage] + STAGE_WEIGHTS[stage] * fraction, 4), f"{stage}: {detail}")

    def checkpoint(stage: str) -> None:
        if is_cancelled():
            raise Cancelled(stage)
        on_stage(stage)
        report(stage, 0.0, "started")

    script_path = job_dir / "script.json"
    research_path = job_dir / "research.json"
    checkpoint("research")
    sheet, budget = None, None
    if research_path.exists():  # resume: the fact sheet is reused, never rebuilt
        from video_studio.research import FactSheet

        sheet = FactSheet.model_validate_json(research_path.read_text())
    elif (
        not script_path.exists()
        and providers.research is not None
        and providers.script.name != "custom"
        and voiceover is None
    ):
        sheet, budget = _research(
            topic,
            research_path,
            providers.research,
            lambda d: report("research", 0.5, d),
            domain=research_domain,
            extra_sources=tuple(extra_research_sources or ()),
        )

    checkpoint("script")
    if not script_path.exists() and voiceover is not None:
        from video_studio.voiceover import build_script

        report("script", 0.3, "transcribing voiceover")
        s, vo_spans = build_script(topic, voiceover, job_dir, settings, transcribe)
        _refuse_unchecked_voiceover(s, settings)
        _write_json(script_path, {**asdict(s), "provider": "voiceover", "spans": vo_spans})
    elif not script_path.exists():
        if sheet is not None and providers.research is not None:
            parsed_outline = None
            if research_outline is not None:
                from video_studio.research.rubric import ReferenceOutline

                parsed_outline = ReferenceOutline.model_validate(research_outline)
            _researched_script(
                topic,
                job_dir,
                sheet,
                providers.research,
                budget,
                providers.script.name,
                outline=parsed_outline,
                rubric_threshold=research_rubric_threshold,
            )
        else:
            s = providers.script.generate(topic)
            _refuse_unchecked_medical(s, providers, settings)
            _write_json(script_path, {**asdict(s), "provider": providers.script.name})
    raw = json.loads(script_path.read_text())
    script = Script(
        title=raw["title"],
        sentences=raw["sentences"],
        search_terms=raw["search_terms"],
        scenes=raw.get("scenes"),
        pauses_ms=raw.get("pauses_ms"),
        lead_ms=raw.get("lead_ms") or 0,
        notes=raw.get("notes"),
        speakers=raw.get("speakers"),
        speaker_voices=raw.get("speaker_voices"),
        sources=raw.get("sources"),
        dialogue_mode=raw.get("dialogue_mode"),
        description=raw.get("description"),
        show_speaker_labels=bool(raw.get("show_speaker_labels", True)),
        user_authored=bool(raw.get("user_authored") or raw.get("provider") in {"custom", "voiceover"}),
    )

    checkpoint("media")
    media_path = job_dir / "media.json"
    if not media_path.exists():
        queries = scene_media_queries(script)
        scene_media_ids = (library_media or {}).get("scene_media_ids")
        if scene_media_ids and tenant_id is not None:
            media = _stage_library_scenes(settings, tenant_id, job_dir, list(scene_media_ids), len(queries), report)
        elif character_id is not None and tenant_id is not None:
            media = _stage_character_scenes(settings, tenant_id, job_dir, str(character_id), len(queries), report)
        else:
            width, height = (template or get_template(DEFAULT_TEMPLATE)).canvas
            media = []
            for i, query in enumerate(queries):
                if is_cancelled():
                    raise Cancelled("media")
                report("media", i / len(queries), f"visual {i + 1}/{len(queries)}")
                r = query.fetch(providers.media, i, job_dir / "media", width, height)
                media.append(
                    {
                        "path": str(r.path.relative_to(job_dir)),
                        "kind": r.kind,
                        "sha256": _sha256(r.path),
                        "provenance": r.provenance.model_dump(exclude_none=True),
                    }
                )
        _write_json(media_path, media)
    media = json.loads(media_path.read_text())

    checkpoint("narration")
    narr_meta = job_dir / "narration.json"
    narration = job_dir / "audio" / "narration.wav"
    if not narr_meta.exists() and voiceover is not None:
        # The voiceover was decoded into narration.wav with the script; the API already checked its length.
        _write_json(
            narr_meta,
            {
                "spans": raw["spans"],
                "sha256": _sha256(narration),
                "provider": "voiceover",
                "engine": "voiceover",
                "source": "upload",
                "license": "user-supplied",
                "upload_id": voiceover.upload_id,
                "upload_sha256": voiceover.sha256,
            },
        )
    elif not narr_meta.exists():
        tail = (template or get_template(DEFAULT_TEMPLATE)).tail_ms
        if sheet is not None:  # the closing sources card counts against the plan's maximum length too
            from video_studio.research.cards import SOURCES_CARD_MS

            tail += SOURCES_CARD_MS
        elif script.sources:
            from video_studio.dialogue import NEWS_SOURCES_CARD_MS

            tail += NEWS_SOURCES_CARD_MS
        if brand_kit_id is not None and tenant_id is not None:
            from video_studio.brand_kit import BrandKitError, brand_kit_root, get_brand_kit

            try:
                _kit = get_brand_kit(brand_kit_root(settings.data_dir), str(tenant_id), str(brand_kit_id))
            except BrandKitError as exc:
                raise RenderError(str(exc)) from exc
            tail += (_kit.intro_clip.duration_ms if _kit.intro_clip is not None else 0) + (
                _kit.outro_clip.duration_ms if _kit.outro_clip is not None else 0
            )
        parts: list[Path] = []
        pauses = script.pauses()
        line_gap_ms = GAP_MS if _preserves_authored_scenes(script) else narration_gap_ms(template)
        total = script.lead_ms
        speaker_tts_cache: dict[tuple[str, float], TTSProvider] = {}
        used_speakers: dict[str, dict] = {}
        line_speakers: list[str] = []
        first_wav_params: tuple[int, int, int] | None = None
        for i, s in enumerate(script.sentences):
            if is_cancelled():
                raise Cancelled("narration")
            report("narration", i / len(script.sentences), f"line {i + 1}/{len(script.sentences)}")
            line_tts = providers.tts
            spk_id: str | None = None
            if (
                script.speakers is not None
                and script.speaker_voices is not None
                and speaker_tts_factory is not None
                and i < len(script.speakers)
            ):
                spk_id = script.speakers[i]
                spk_cfg = script.speaker_voices[spk_id]
                key = (str(spk_cfg["voice"]), float(spk_cfg.get("speed", 1.0)))
                if key not in speaker_tts_cache:
                    speaker_tts_cache[key] = speaker_tts_factory(key[0], key[1])
                line_tts = speaker_tts_cache[key]
                used_speakers[spk_id] = {**spk_cfg, **tts_provenance(line_tts)}
            part = line_tts.synthesize(s, job_dir / "audio" / f"line_{i:02d}.wav")
            dur = wav_duration_ms(part)
            if dur <= 0:
                raise ProviderError(f"TTS produced empty audio for {part.name}", retryable=True)
            if used_speakers:
                import wave

                if first_wav_params is None:
                    with wave.open(str(part), "rb") as w_in:
                        first_wav_params = (w_in.getnchannels(), w_in.getsampwidth(), w_in.getframerate())
                else:
                    from video_studio.dialogue import ensure_wav_format

                    ensure_wav_format(
                        part,
                        channels=first_wav_params[0],
                        sampwidth=first_wav_params[1],
                        sample_rate=first_wav_params[2],
                    )
                    dur = wav_duration_ms(part)
            projected = total + (line_gap_ms + pauses[i - 1] if parts else 0) + dur
            # Always keep the first sentence; stop before a sentence that would push past the plan's length.
            if max_duration_ms is not None and parts and projected + tail > max_duration_ms:
                script = _truncated(script, i)
                if sheet is not None:
                    _check_truncated(sheet, script.sentences, raw.get("claims", [])[:i])
                kept = {k: getattr(script, k) for k in ("sentences", "scenes", "pauses_ms", "notes", "speakers")}
                _write_json(script_path, {**raw, **kept, "truncated_to_ms": max_duration_ms})
                media = media[: len(scene_starts(script))]
                _write_json(media_path, media)
                break
            parts.append(part)
            if spk_id is not None:
                line_speakers.append(spk_id)
            total = projected
        spans = concat_wavs(
            parts, narration, gap_ms=line_gap_ms, pauses_ms=pauses[: len(parts)], lead_ms=script.lead_ms
        )
        narrator = tts_provenance(providers.tts)
        extra_narr: dict = {}
        if used_speakers:
            extra_narr = {"speakers": used_speakers, "line_speakers": line_speakers}
        _write_json(
            narr_meta,
            {"spans": spans, "sha256": _sha256(narration), "provider": narrator["engine"], **narrator, **extra_narr},
        )
    narr = json.loads(narr_meta.read_text())

    checkpoint("timeline")
    warnings: list[str] = []
    tl_path = job_dir / "timeline.json"
    if not tl_path.exists():
        spans = [tuple(s) for s in narr["spans"]]
        cues = None
        if settings.caption_timing == "whisper" or narr.get("engine") == "voiceover":
            cues = _aligned_cues(
                job_dir,
                narration,
                script,
                spans,
                settings,
                template,
                force_reference=narr.get("engine") != "voiceover",
            )
        tl = plan_timeline(
            script,
            media,
            str(narration.relative_to(job_dir)),
            narr["sha256"],
            spans,
            template=template,
            cues=cues,
            effects=None,
            cuts=None,
            narrator={k: narr[k] for k in NARRATOR_KEYS if k in narr},
        )
        visual_cuts = [v.start_ms for v in tl.visuals()[1:]]
        effects = plan_job_effects(template, settings, seed or job_dir.name, spans, script, look, cuts_ms=visual_cuts)
        if warning := pack_warning(template, look, effects):
            warnings.append(warning)
        if library_media and tenant_id is not None:
            canvas = (template or get_template(DEFAULT_TEMPLATE)).canvas
            effects = _merge_library_effects(
                effects, settings, tenant_id, job_dir, canvas, seed or job_dir.name, library_media
            )
        tl = tl.model_copy(
            update={
                "effects": effects,
                "cuts": plan_cuts(template, look, effects, visual_cuts),
            }
        )
        if sheet is not None:
            tl = _with_research_cards(tl, job_dir, sheet, script.title, raw.get("claims", [])[: len(script.sentences)])
        elif script.sources:
            from video_studio.dialogue import NewsSource, add_news_sources_card, build_news_description

            parsed_sources = [NewsSource.model_validate(s) for s in script.sources]
            desc_text = script.description or build_news_description(script.title, [], [], parsed_sources)
            (job_dir / "description.txt").write_text(desc_text, encoding="utf-8")
            tl = add_news_sources_card(tl, parsed_sources)
        if captions is not None:
            tl = with_caption_choice(tl, job_dir, captions)
        if brand_kit_id is not None and tenant_id is not None:
            from video_studio.brand_kit import BrandKitError, apply_brand_kit_to_timeline, brand_kit_root

            try:
                tl = apply_brand_kit_to_timeline(
                    brand_kit_root(settings.data_dir),
                    tenant_id=str(tenant_id),
                    timeline=tl,
                    job_dir=job_dir,
                    kit_id=str(brand_kit_id),
                )
            except BrandKitError as exc:
                raise RenderError(str(exc)) from exc
        _write_json(tl_path, tl.model_dump(mode="json"))
    tl = Timeline.model_validate_json(tl_path.read_text())

    checkpoint("render")
    out = job_dir / "output.mp4"
    srt = job_dir / "captions.srt"
    if not out.exists():

        def render_timeline(tl: Timeline) -> None:
            try:
                render(
                    tl,
                    job_dir,
                    job_dir / "work",
                    out,
                    timeout_s=settings.render_timeout_s,
                    progress=lambda f, d: report("render", f, d),
                    effects_root=_effects_root_for(tl, job_dir, settings),
                    is_cancelled=is_cancelled,
                )
            except RenderCancelled as exc:
                raise Cancelled("render") from exc

        try:
            render_timeline(tl)
        except RenderError as exc:
            if tl.effects is None:
                raise
            # A pack file that passes the size/checksum checks can still be unreadable to ffmpeg. Effects are
            # optional, so drop them for good (a retry reads timeline.json and must not hit the same file).
            log.warning("effects: render failed with effects (%s); re-rendering without them", str(exc)[-300:])
            warnings.append("The film effects could not be rendered, so this video has plain transitions.")
            # Plain xfade transitions replace the pack's on the cuts, unless the job asked for hard cuts.
            defaults = plan_cuts(template, look, None, [v.start_ms for v in tl.visuals()[1:]])
            cuts = sorted({c.at_ms: c for c in [*defaults, *tl.cuts]}.values(), key=lambda cut: cut.at_ms)
            tl = Timeline.model_validate({**tl.model_dump(mode="json"), "effects": None, "cuts": cuts})
            _write_json(tl_path, tl.model_dump(mode="json"))
            render_timeline(tl)
    cues = [Cue(c.text, c.start_ms, c.duration_ms) for c in tl.captions()]
    cues += [Cue(c.srt_text(), c.start_ms, c.duration_ms) for c in tl.cards() if c.role == "sources"]
    srt.write_text(to_srt(cues))
    from video_studio.export_formats import write_captions_vtt

    vtt_items = [
        *tl.captions(),
        *(Cue(c.srt_text(), c.start_ms, c.duration_ms) for c in tl.cards() if c.role == "sources"),
    ]
    write_captions_vtt(vtt_items, job_dir / "captions.vtt")
    from video_studio.finisher import finish_master

    finish = finish_master(settings, out, tl.duration_ms)
    try:
        from video_studio.audio_polish import AudioPolishError, loudnorm_verify_dict, polish_final_mix

        loudnorm_result = polish_final_mix(out, timeout_s=min(settings.render_timeout_s, 180))
    except AudioPolishError as exc:
        log.warning("audio polish skipped on final mix %s: %s", out.name, exc)
        loudnorm_result = None
    summary = verify_output(out, tl)
    if loudnorm_result is not None:
        summary["loudnorm"] = loudnorm_verify_dict(loudnorm_result)
    summary.update(finish)
    summary.update(
        {
            "ok": True,
            "sha256": _sha256(out),
            "captions": len(tl.captions()),
            "scenes": len(tl.visuals()),
            "title": script.title,
            "longform": bool(tl.is_landscape or tl.duration_ms > 180_000),
        }
    )
    if template is not None:
        summary["template"] = template.id
    if brand_kit_id is not None:
        summary["brand_kit_id"] = str(brand_kit_id)
    if character_id is not None:
        summary["character_id"] = str(character_id)
        if character_identity_hash is not None:
            summary["character_identity_hash"] = str(character_identity_hash)
    if sheet is not None:
        summary["research"] = _research_summary(job_dir, sheet)
    if script.dialogue_mode is not None:
        summary["dialogue"] = {
            "mode": script.dialogue_mode,
            "speakers": list(script.speaker_voices.keys()) if script.speaker_voices else [],
            "voices": {k: v["voice"] for k, v in (script.speaker_voices or {}).items()},
            "turns": len(script.sentences),
            "sources": len(script.sources or []),
            "description_file": "description.txt" if (job_dir / "description.txt").is_file() else None,
        }
    if (
        derived
        and raw.get("provider") == "director"
        and any(
            item.get("provenance", {}).get("source") == "openrouter_image" and item["provenance"].get("engine")
            for item in media
        )
    ):
        # A derived edit reuses the parent's reviewed frames and makes no image dispatch of its own.
        summary["media_cost_usd"] = 0.0
    elif providers.media.name == "openrouter_image" and any(
        item.get("provenance", {}).get("source") == "openrouter_image" and item["provenance"].get("engine")
        for item in media
    ):
        summary["media_cost_usd"] = float(providers.media.recorded_cost(job_dir / "media", job_id=job_dir.name))
    elif providers.media_budgets:
        summary["media_cost_usd"] = round(sum(b.spent_usd for b in providers.media_budgets), 6)
    if warnings:
        summary["warnings"] = warnings
    _write_json(job_dir / "verify.json", summary)
    on_progress(1.0, "verified")
    return summary
