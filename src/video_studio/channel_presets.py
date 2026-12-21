"""Importable channel presets carried over from Aividio (default, podcastclippings, spiritrising).

All built-in presets are **paused by default** (empty publishing cadence, no YouTube channel binding,
no OAuth tokens, no secrets, and no bundled third-party brand images — tenants upload their own
logo/watermark via the brand kit API). Importing a preset persists its channel profile (niche,
audience, tone, caption style, speed, template, and linked brand kit) without forcing server-specific
TTS voices or unapplied production overrides onto jobs.
"""

from __future__ import annotations

import logging
import math
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from video_studio import channels
from video_studio.brand_kit import BrandKit, brand_kit_root, delete_brand_kit
from video_studio.brand_kit_yaml import import_brand_kit_from_yaml
from video_studio.caption_presets import LEGACY_CAPTION_ALIASES, is_known_caption_style
from video_studio.channels import Cadence, ChannelConfig
from video_studio.config import get_settings
from video_studio.db import ChannelProfile
from video_studio.templates import TRANSITIONS

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9-]+")
log = logging.getLogger(__name__)
_MUSIC_CLEAN_RE = re.compile(r"[^a-z0-9._-]+")
_STUDIO_VOICE_RE = re.compile(r"^[a-z][fm]_[a-z0-9]+$")

# Map legacy Aividio caption styles onto canonical Studio/preset names when importing a channel YAML.
_LEGACY_CHANNEL_CAPTION_MAP: dict[str, str] = {
    "bold_centered": "outline_bold",
    "tiktok": "tiktok_viral",
    "highlight": "highlight",
}

# Map legacy OpenAI/ElevenLabs short voice aliases onto built-in Studio Kokoro voices.
_LEGACY_VOICE_MAP: dict[str, str] = {
    "onyx": "am_michael",
    "nova": "af_nova",
    "echo": "am_adam",
    "alloy": "af_heart",
    "fable": "bm_george",
    "shimmer": "af_bella",
}

# Map legacy channel transition names onto valid Studio `templates.TRANSITIONS` entries.
_LEGACY_TRANSITION_MAP: dict[str, str] = {
    "cut": "none",
    "none": "none",
    "crossfade": "dissolve",
    "dissolve": "dissolve",
    "fade": "fade",
    "fade_black": "fadeblack",
    "fadeblack": "fadeblack",
    "fade_white": "fadewhite",
    "fadewhite": "fadewhite",
    "slide": "slideleft",
    "slide_left": "slideleft",
    "slide_right": "slideright",
    "zoom": "fadeblack",
}


class ChannelPresetError(ValueError):
    """Raised when a channel preset key or YAML definition is invalid."""


class ChannelPresetConflictError(ChannelPresetError):
    """Raised when importing a channel preset would duplicate an existing tenant channel slug."""


class ChannelPresetSpec(BaseModel):
    """Immutable, paused channel preset ready to import into a tenant's workspace."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str = Field(pattern=channels.SLUG)
    slug: str = Field(pattern=channels.SLUG)
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=500)
    paused: Literal[True] = True
    config: ChannelConfig
    brand_kit_yaml: dict[str, Any] = Field(default_factory=dict)
    production_defaults: dict[str, Any] = Field(default_factory=dict)


def _slugify(raw: str, fallback: str = "channel-preset") -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", raw.strip().lower().replace("_", "-")).strip("-")
    if len(cleaned) < 2:
        cleaned = fallback
    return cleaned[:48]


def _clamp_speed(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return max(0.7, min(1.3, val))


def _resolve_channel_voice(raw: Any, *, default: str = "am_adam") -> str:
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in _LEGACY_VOICE_MAP:
            return _LEGACY_VOICE_MAP[cleaned]
        if _STUDIO_VOICE_RE.fullmatch(cleaned):
            return cleaned
    return default


def _resolve_channel_transition(raw: Any) -> str:
    if isinstance(raw, str):
        cleaned = raw.strip().lower().replace("-", "_")
        if cleaned in _LEGACY_TRANSITION_MAP:
            return _LEGACY_TRANSITION_MAP[cleaned]
        if cleaned in TRANSITIONS:
            return cleaned
    return "dissolve"


def _resolve_channel_music(raw: Any) -> str:
    if isinstance(raw, str) and raw.strip():
        cleaned = _MUSIC_CLEAN_RE.sub("-", raw.strip().lower()).strip(".-")
        if cleaned and cleaned[0].isalnum():
            return cleaned[:128]
    return "ambient"


def _volume_to_gain_db(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        vol = float(raw)
    except (TypeError, ValueError):
        return None
    if vol <= 0.0:
        return -48.0
    db = round(20.0 * math.log10(min(1.0, vol)), 1)
    return max(-48.0, min(0.0, db))


def _resolve_channel_caption_style(raw: Any) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if cleaned in _LEGACY_CHANNEL_CAPTION_MAP:
        return _LEGACY_CHANNEL_CAPTION_MAP[cleaned]
    if cleaned in LEGACY_CAPTION_ALIASES:
        return LEGACY_CAPTION_ALIASES[cleaned]
    if is_known_caption_style(cleaned):
        return cleaned
    return None


def parse_legacy_channel_yaml(
    data: Mapping[str, Any],
    *,
    key: str | None = None,
    description: str = "",
) -> ChannelPresetSpec:
    """Parse an Aividio ``channel_profiles/*.yml`` mapping into a paused, secret-free ``ChannelPresetSpec``.

    Strips any OAuth credentials, tokens, external YouTube channel IDs, and posting schedules so
    imported presets never auto-publish or bind to another account.
    """
    if not isinstance(data, Mapping):
        raise ChannelPresetError("channel YAML must be a mapping")

    name = str(data.get("name") or key or "Imported Channel").strip()[:200]
    preset_key = _slugify(key or name)
    niche = str(data.get("niche") or "").strip()[:200]
    audience = str(data.get("target_audience") or data.get("audience") or "").strip()[:500]

    content = data.get("content") if isinstance(data.get("content"), Mapping) else {}
    voice = data.get("voice") if isinstance(data.get("voice"), Mapping) else {}
    video = data.get("video") if isinstance(data.get("video"), Mapping) else {}
    music = data.get("music") if isinstance(data.get("music"), Mapping) else {}
    thumbnail = data.get("thumbnail") if isinstance(data.get("thumbnail"), Mapping) else {}
    youtube = data.get("youtube") if isinstance(data.get("youtube"), Mapping) else {}

    tone = str(content.get("tone") or "").strip()[:200]
    raw_fmt = str(video.get("format") or "portrait").strip().lower()
    fmt: Literal["short", "long"] = "long" if raw_fmt in {"landscape", "long", "16:9"} else "short"

    dur_min = video.get("target_duration_min")
    dur_max = video.get("target_duration_max")
    target_min_s: int | None = None
    target_max_s: int | None = None
    if isinstance(dur_min, int | float):
        target_min_s = max(10, min(1800, int(dur_min)))
    if isinstance(dur_max, int | float):
        target_max_s = max(10, min(1800, int(dur_max)))
    if target_min_s is not None and target_max_s is not None and target_max_s >= target_min_s:
        duration_s = int(round((float(target_min_s) + float(target_max_s)) / 2.0))
    else:
        duration_s = 600 if fmt == "long" else 45
    duration_s = max(10, min(1800, duration_s))

    raw_lang = str(youtube.get("default_language") or "en").strip()
    language = raw_lang if re.fullmatch(r"[a-z]{2,3}(-[A-Z]{2})?", raw_lang) else "en"

    raw_caption = video.get("caption_style")
    caption_style = _resolve_channel_caption_style(raw_caption)
    speed = _clamp_speed(voice.get("speed"))
    studio_voice = _resolve_channel_voice(voice.get("voice_id"))
    studio_transition = _resolve_channel_transition(video.get("transition"))
    studio_music = _resolve_channel_music(music.get("genre"))
    music_gain_db = _volume_to_gain_db(music.get("volume"))
    visual_style = str(thumbnail.get("style") or "").strip()[:500]

    # Pick a matching Studio template while keeping presets decoupled from legacy script styles
    if niche.lower() in {"spirituality", "meditation", "mindfulness"}:
        template = "calm"
    elif fmt == "short":
        template = "karaoke"
    else:
        template = "bold"

    config = ChannelConfig(
        audience=audience,
        niche=niche,
        language=language,
        tone=tone,
        template=template,
        voice=None,
        speed=speed,
        caption_style=caption_style,
        visual_style=visual_style,
        format=fmt,
        duration_s=duration_s,
        # Paused by default: empty publishing cadence, no auto-posting
        cadence=Cadence(days=[], times=[]),
    )

    # Extract non-secret brand_kit / brand block if present (strip local image paths from presets)
    brand_kit_yaml: dict[str, Any] = {}
    if isinstance(data.get("brand_kit"), Mapping):
        bk_copy = dict(data["brand_kit"])
        for path_key in ("logo_path", "watermark_path", "intro_video_path", "outro_video_path"):
            bk_copy[path_key] = None
        brand_kit_yaml = {"name": name, "brand_kit": bk_copy}
    elif isinstance(data.get("brand"), Mapping):
        brand_block = {
            k: v
            for k, v in data["brand"].items()
            if k not in ("logo", "logo_path", "watermark", "watermark_path", "intro_video_path", "outro_video_path")
        }
        brand_kit_yaml = {"name": name, "brand": brand_block}

    production_defaults: dict[str, Any] = {
        "paused": True,
        "script_style": str(content.get("script_style") or ""),
        "typical_topics": list(content.get("typical_topics") or []),
        "intro_hook_style": str(content.get("intro_hook_style") or ""),
        "cta_style": str(content.get("cta_style") or ""),
        "resolution": str(video.get("resolution") or ("1920x1080" if fmt == "long" else "1080x1920")),
        "transition": str(video.get("transition") or "crossfade"),
        "studio_transition": studio_transition,
        "legacy_caption_style": str(raw_caption or ""),
        "caption_font": str(video.get("caption_font") or "Montserrat-Bold"),
        "caption_font_size": int(video.get("caption_font_size") or 48),
        "music_genre": studio_music,
        "music_volume": float(music.get("volume") if music.get("volume") is not None else 0.15),
        "music_gain_db": music_gain_db,
        "legacy_voice_provider": str(voice.get("provider") or ""),
        "legacy_voice_id": str(voice.get("voice_id") or ""),
        "studio_voice": studio_voice,
        "export_platforms": list(data.get("export_platforms") or []),
    }
    if target_min_s is not None:
        production_defaults["target_duration_min_s"] = target_min_s
    if target_max_s is not None:
        production_defaults["target_duration_max_s"] = target_max_s

    return ChannelPresetSpec(
        key=preset_key,
        slug=preset_key,
        name=name,
        description=description or f"Paused channel preset for {name} ({niche or fmt}).",
        paused=True,
        config=config,
        brand_kit_yaml=brand_kit_yaml,
        production_defaults=production_defaults,
    )


def load_legacy_channel_yaml_file(path: str | Path, *, key: str | None = None) -> ChannelPresetSpec:
    """Load an Aividio channel profile YAML file from disk as a paused, secret-free preset."""
    yaml_path = Path(path)
    if not yaml_path.is_file():
        raise FileNotFoundError(f"Channel profile YAML not found: {yaml_path}")
    loaded = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, Mapping):
        raise ChannelPresetError("channel YAML root must be a mapping")
    return parse_legacy_channel_yaml(loaded, key=key or yaml_path.stem)


# ---------------------------------------------------------------------------
# Built-in Aividio carry-over channel presets (paused, no secrets, no OAuth)
# ---------------------------------------------------------------------------

CHANNEL_PRESETS: dict[str, ChannelPresetSpec] = {
    "default": parse_legacy_channel_yaml(
        {
            "name": "Default Channel",
            "niche": "educational",
            "target_audience": "General audience interested in informative content",
            "content": {
                "tone": "informative, engaging, conversational",
                "script_style": "listicle",
                "typical_topics": ["interesting facts", "how things work", "top 10 lists"],
                "intro_hook_style": "question",
                "cta_style": "gentle",
            },
            "voice": {"voice_id": "", "stability": 0.5, "similarity_boost": 0.75, "speed": 1.0},
            "video": {
                "format": "landscape",
                "resolution": "1920x1080",
                "target_duration_min": 480,
                "target_duration_max": 900,
                "transition": "crossfade",
                "caption_style": "bold_centered",
                "caption_font": "Montserrat-Bold",
                "caption_color": "#FFFFFF",
                "caption_outline_color": "#000000",
                "caption_font_size": 48,
            },
            "music": {"genre": "ambient", "volume": 0.15, "source": "local"},
            "thumbnail": {
                "style": "cinematic, dramatic lighting, bold text overlay",
                "include_text": True,
                "text_position": "center",
            },
            "youtube": {"default_language": "en", "schedule": None},
            "brand_kit": {
                "logo_path": None,
                "logo_position": "top_right",
                "logo_opacity": 0.8,
                "logo_scale": 0.1,
                "colors": {
                    "primary": "#FFFFFF",
                    "secondary": "#000000",
                    "accent": "#FF5733",
                    "background": "#1A1A2E",
                    "text": "#FFFFFF",
                },
                "fonts": {"heading": "Montserrat-Bold", "body": "Open Sans", "caption": "Montserrat-Bold"},
                "intro_video_path": None,
                "outro_video_path": None,
                "watermark_path": None,
                "watermark_position": "bottom_right",
                "watermark_opacity": 0.3,
                "lower_third_style": {
                    "bg_color": "#000000CC",
                    "text_color": "#FFFFFF",
                    "font": "Montserrat-Bold",
                    "font_size": 36,
                    "position": "bottom_left",
                    "padding": 20,
                    "margin_bottom": 80,
                },
            },
            "export_platforms": ["youtube"],
        },
        key="default",
        description="Landscape educational listicle preset (paused, no posting schedule).",
    ),
    "podcastclippings": parse_legacy_channel_yaml(
        {
            "name": "PodcastClippings",
            "niche": "podcast highlights",
            "target_audience": ("Podcast fans, people who want quick takeaways from long episodes, busy professionals"),
            "content": {
                "tone": "energetic, conversational, punchy, direct",
                "script_style": "listicle",
                "typical_topics": [
                    "podcast highlights",
                    "interview clips",
                    "best moments",
                    "viral podcast moments",
                    "expert insights",
                    "motivational speeches",
                    "debate highlights",
                ],
                "intro_hook_style": "bold_statement",
                "cta_style": "direct",
            },
            "voice": {"provider": "openai", "voice_id": "onyx", "stability": 0.5, "speed": 1.05},
            "video": {
                "format": "portrait",
                "resolution": "1080x1920",
                "transition": "cut",
                "caption_style": "tiktok",
                "caption_font": "Montserrat-Bold",
                "caption_color": "#FFFFFF",
                "caption_outline_color": "#000000",
                "caption_font_size": 72,
            },
            "music": {"genre": "electronic", "volume": 0.08},
            "thumbnail": {
                "style": (
                    "bold text overlay, high contrast, dramatic expressions, podcast microphone, dark background"
                ),
                "include_text": True,
            },
            "youtube": {"default_language": "en"},
        },
        key="podcastclippings",
        description="Vertical 9:16 punchy podcast-clip preset with viral captions (paused, no posting schedule).",
    ),
    "spiritrising": parse_legacy_channel_yaml(
        {
            "name": "SpiritRising2026",
            "niche": "spirituality",
            "target_audience": (
                "Spiritual seekers, meditation practitioners, people interested in awakening and consciousness"
            ),
            "content": {
                "tone": "calm, introspective, wise, encouraging",
                "script_style": "listicle",
                "typical_topics": [
                    "spiritual awakening",
                    "meditation techniques",
                    "signs from the universe",
                    "chakra healing",
                    "manifestation",
                    "inner peace",
                    "mindfulness",
                    "energy healing",
                ],
                "intro_hook_style": "question",
                "cta_style": "gentle",
            },
            "voice": {"provider": "openai", "voice_id": "nova", "stability": 0.6, "speed": 0.95},
            "video": {
                "format": "landscape",
                "resolution": "1920x1080",
                "transition": "crossfade",
                "caption_style": "highlight",
                "caption_font": "Montserrat-Bold",
                "caption_color": "#FFFFFF",
                "caption_outline_color": "#000000",
                "caption_font_size": 52,
            },
            "music": {"genre": "ambient", "volume": 0.12},
            "thumbnail": {
                "style": "mystical, ethereal atmosphere, cosmic colors, spiritual symbols, dramatic lighting",
                "include_text": True,
            },
            "brand_kit": {
                "logo_path": None,
                "watermark_path": None,
                "colors": {
                    "primary": "#FFFFFF",
                    "secondary": "#1A1A2E",
                    "accent": "#E2B714",
                    "background": "#121226",
                    "text": "#FFFFFF",
                },
                "fonts": {"heading": "Montserrat-Bold", "body": "Open Sans", "caption": "Montserrat-Bold"},
                "lower_third_style": {
                    "bg_color": "#121226CC",
                    "text_color": "#FFFFFF",
                    "font": "Montserrat-Bold",
                    "font_size": 36,
                    "position": "bottom_left",
                    "padding": 20,
                    "margin_bottom": 80,
                },
            },
            # Intentionally no channel_id / no OAuth / no posting schedule / no bundled logo image
            "youtube": {"default_language": "en"},
        },
        key="spiritrising",
        description=(
            "Calm spirituality landscape preset (paused, no posting schedule; upload your own logo/watermark)."
        ),
    ),
}


def list_channel_presets() -> tuple[ChannelPresetSpec, ...]:
    """Return all built-in paused channel presets in deterministic order."""
    return tuple(CHANNEL_PRESETS[k] for k in ("default", "podcastclippings", "spiritrising"))


def get_channel_preset(key: str) -> ChannelPresetSpec:
    """Look up a built-in channel preset by key (case-insensitive)."""
    cleaned = key.strip().lower().replace("_", "-")
    if cleaned not in CHANNEL_PRESETS:
        valid = ", ".join(sorted(CHANNEL_PRESETS))
        raise ChannelPresetError(f"unknown channel preset {key!r}; choose one of {valid}")
    return CHANNEL_PRESETS[cleaned]


def import_channel_preset_brand_kit(
    storage_root: Path,
    *,
    tenant_id: uuid.UUID | str,
    preset_key: str,
    slug: str | None = None,
    is_default: bool = False,
) -> BrandKit:
    """Import the brand kit block (colors, fonts, lower-third defaults; no bundled logo) for a channel preset."""
    preset = get_channel_preset(preset_key)
    yaml_payload = preset.brand_kit_yaml or {"name": preset.name}
    return import_brand_kit_from_yaml(
        storage_root,
        tenant_id=tenant_id,
        yaml_source=yaml_payload,
        name=preset.name,
        slug=slug or preset.slug,
        is_default=is_default,
        allow_local_assets=False,
    )


def import_channel_preset(
    db: Session,
    tenant_id: uuid.UUID,
    preset_key: str,
    *,
    slug: str | None = None,
    name: str | None = None,
    storage_root: Path | None = None,
) -> ChannelProfile:
    """Import a built-in paused channel preset into the tenant's ``ChannelProfile`` table.

    Creates and links a tenant ``BrandKit`` when the preset defines brand settings, checking for
    slug conflicts first and cleaning up any newly created brand kit if the profile insert fails.
    Always creates an unbound, paused profile (``youtube_channel_id=None``, empty cadence, no OAuth).
    """
    preset = get_channel_preset(preset_key)
    target_slug = slug if slug is not None else preset.slug
    if name is not None:
        target_name = name.strip()
        if not target_name:
            raise ValueError("channel name must not be blank")
        if len(target_name) > 200:
            raise ValueError("channel name must be at most 200 characters")
    else:
        target_name = preset.name

    existing_id = db.scalar(
        select(ChannelProfile.id).where(
            ChannelProfile.tenant_id == tenant_id,
            ChannelProfile.slug == target_slug,
        )
    )
    if existing_id is not None:
        raise ChannelPresetConflictError("a channel with that slug already exists")

    config = preset.config
    created_kit: BrandKit | None = None
    bk_root: Path | None = None
    cleaned = False

    def _cleanup_new_kit() -> None:
        nonlocal cleaned
        if cleaned or created_kit is None or bk_root is None:
            return
        cleaned = True
        try:
            delete_brand_kit(bk_root, tenant_id, created_kit.kit_id)
        except Exception:
            log.warning("failed to clean up brand kit %s after channel preset import rollback", created_kit.kit_id)

    def _on_after_commit(_session: Session) -> None:
        if event.contains(db, "after_rollback", _on_after_rollback):
            event.remove(db, "after_rollback", _on_after_rollback)

    def _on_after_rollback(_session: Session) -> None:
        if event.contains(db, "after_commit", _on_after_commit):
            event.remove(db, "after_commit", _on_after_commit)
        _cleanup_new_kit()

    if preset.brand_kit_yaml:
        bk_root = storage_root if storage_root is not None else brand_kit_root(get_settings().data_dir)
        created_kit = import_brand_kit_from_yaml(
            bk_root,
            tenant_id=tenant_id,
            yaml_source=preset.brand_kit_yaml,
            name=target_name,
            slug=target_slug,
            is_default=False,
            allow_local_assets=False,
        )
        config = config.model_copy(update={"brand_kit_id": created_kit.kit_id})
        event.listen(db, "after_commit", _on_after_commit, once=True)
        event.listen(db, "after_rollback", _on_after_rollback, once=True)

    try:
        profile = channels.create(
            db,
            tenant_id,
            target_slug,
            target_name,
            config,
            youtube_channel_id=None,
        )
        db.flush()
    except Exception:
        if created_kit is not None and bk_root is not None:
            db.rollback()
            _cleanup_new_kit()
        raise
    return profile


__all__ = [
    "CHANNEL_PRESETS",
    "ChannelPresetConflictError",
    "ChannelPresetError",
    "ChannelPresetSpec",
    "get_channel_preset",
    "import_channel_preset",
    "import_channel_preset_brand_kit",
    "list_channel_presets",
    "load_legacy_channel_yaml_file",
    "parse_legacy_channel_yaml",
]
