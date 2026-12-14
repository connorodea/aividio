"""Presets and brand kits (S10): tenant-owned saved settings that fill a new job's unset options.

A preset holds production settings (template, voice, speed, visuals, transition, effects, caption look). A brand kit
holds a client's look (caption style, font, emoji, colours, logo address). Both are applied when a job is created:
the job copies the values into its own options and records {id, name, kind}, so editing or deleting a preset never
changes a job that already exists. Precedence, highest first: the request, the preset, the brand kit, the channel.

Colours and the logo address are stored and returned for clients that draw their own graphics; the caption renderer
does not read them yet.
"""

import json
import re
import uuid
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.db import Job, Preset

KINDS = ("preset", "brand_kit")
_HEX = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_TEMPLATE_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_MUSIC_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")

VoiceId = Annotated[
    str,
    Field(
        min_length=4,
        max_length=80,
        pattern=(
            r"^([a-z][fm]_[a-z0-9]+|voicebox:[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
            r"|custom:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
        ),
    ),
]


class PresetError(ValueError):
    """A preset or brand kit is invalid."""


def _known_style(v: str | None) -> str | None:
    from video_studio.caption_styles import STYLES, is_known_style

    if v is not None and not is_known_style(v):
        raise ValueError(f"unknown caption style; choose one of {', '.join(STYLES)}")
    return v


def _known_transition(v: str | None) -> str | None:
    from video_studio.templates import TRANSITIONS

    if v is not None and v not in TRANSITIONS:
        raise ValueError(f"unknown transition; choose one of {', '.join(TRANSITIONS)}")
    return v


def _valid_template_slug(v: str | None) -> str | None:
    if v is not None and not _TEMPLATE_SLUG.fullmatch(v):
        raise ValueError("template must be a lowercase hyphenated slug")
    return v


def _valid_music_id(v: str | None) -> str | None:
    if v is not None:
        if ".." in v or not _MUSIC_ID.fullmatch(v):
            raise ValueError("music must be 'none' or a safe lowercase track identifier")
    return v


class PresetConfig(BaseModel):
    """Job settings a preset can hold. Each is optional; an unset key leaves the job's own default."""

    model_config = ConfigDict(extra="forbid")
    template: str | None = Field(default=None, min_length=1, max_length=96)
    voice: VoiceId | None = None
    speed: float | None = Field(default=None, ge=0.7, le=1.3, allow_inf_nan=False)
    visuals: Literal["ai", "stock"] | None = None
    visual_style: str | None = Field(
        default=None, min_length=2, max_length=64, validation_alias=AliasChoices("visual_style", "style")
    )
    quality_tier: Literal["standard", "high", "ultra"] | None = Field(
        default=None, validation_alias=AliasChoices("quality_tier", "model_tier")
    )
    transition: str | None = Field(default=None, min_length=1, max_length=60)
    effects: bool | None = None
    music: str | None = Field(default=None, min_length=1, max_length=128)
    caption_style: str | None = None
    caption_font: uuid.UUID | None = None
    caption_emoji: bool | None = None

    _template = field_validator("template")(_valid_template_slug)
    _music = field_validator("music")(_valid_music_id)
    _style = field_validator("caption_style")(_known_style)
    _transition = field_validator("transition")(_known_transition)

    @model_validator(mode="after")
    def _pack_transition_needs_effects(self) -> "PresetConfig":
        from video_studio.templates import PACK_TRANSITIONS

        if self.transition in PACK_TRANSITIONS and self.effects is False:
            raise ValueError("this transition comes from the effects pack; it needs effects on")
        return self


class Colors(BaseModel):
    model_config = ConfigDict(extra="forbid")
    primary: str | None = None
    accent: str | None = None

    @field_validator("primary", "accent")
    @classmethod
    def _hex(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not _HEX.fullmatch(v):
            raise ValueError("colours are hex, like #1a2b3c or #fff")
        v = v.lower()
        return "#" + "".join(c * 2 for c in v[1:]) if len(v) == 4 else v


class BrandKitConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    caption_style: str | None = None
    caption_font: uuid.UUID | None = None
    caption_emoji: bool | None = None
    colors: Colors | None = None
    # Stored as given and never fetched by the server.
    logo_url: str | None = Field(default=None, max_length=2048, pattern=r"^https://\S+$")

    _style = field_validator("caption_style")(_known_style)


CONFIGS: dict[str, type[BaseModel]] = {"preset": PresetConfig, "brand_kit": BrandKitConfig}
# The config keys that become job fields; colours and logo stay on the kit.
JOB_KEYS = tuple(PresetConfig.model_fields)


def check_config(kind: str, config: dict) -> dict:
    """The config as validated for its kind, with unset keys left out."""
    try:
        return CONFIGS[kind].model_validate(config).model_dump(mode="json", exclude_none=True)
    except KeyError as exc:
        raise PresetError(f"kind must be one of {', '.join(KINDS)}") from exc


def job_defaults(row: Preset) -> dict:
    """The stored settings that map onto JobCreate fields."""
    return {k: v for k, v in row.config.items() if k in JOB_KEYS}


def snapshot(row: Preset) -> dict:
    return {"id": str(row.id), "name": row.name, "kind": row.kind}


def owned(db: Session, tenant_id: uuid.UUID, preset_id: uuid.UUID, kind: str | None = None) -> Preset | None:
    q = select(Preset).where(Preset.id == preset_id, Preset.tenant_id == tenant_id)
    if kind is not None:
        q = q.where(Preset.kind == kind)
    return db.execute(q).scalar_one_or_none()


def extract_job_preset_config(job: Job, job_dir_path: Path | None = None) -> dict:
    """Extract reusable PresetConfig settings from a tenant-owned video job and its rendered artifacts (if any)."""
    opts = dict(job.options or {})
    extracted: dict = {}
    if job.template:
        extracted["template"] = job.template
    for key in (
        "voice",
        "speed",
        "visuals",
        "transition",
        "effects",
        "music",
        "caption_style",
        "caption_font",
        "caption_emoji",
    ):
        if key in opts and opts[key] is not None:
            extracted[key] = opts[key]

    # Enrich unset settings from on-disk artifacts (timeline.json / narration.json) when the job has run.
    if job_dir_path is not None and job_dir_path.is_dir() and not job_dir_path.is_symlink():
        tl_path = job_dir_path / "timeline.json"
        if tl_path.is_file() and not tl_path.is_symlink():
            try:
                tl_raw = json.loads(tl_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                tl_raw = {}
            if isinstance(tl_raw, dict):
                if "caption_style" not in extracted and isinstance(tl_raw.get("caption_preset"), dict):
                    st = tl_raw["caption_preset"].get("style")
                    if isinstance(st, str) and st:
                        extracted["caption_style"] = st
                    emoji = tl_raw["caption_preset"].get("emoji")
                    if "caption_emoji" not in extracted and isinstance(emoji, bool):
                        extracted["caption_emoji"] = emoji
                if "music" not in extracted and isinstance(tl_raw.get("effects"), dict):
                    mus = tl_raw["effects"].get("music")
                    if isinstance(mus, dict) and isinstance(mus.get("asset_id"), str) and mus["asset_id"]:
                        extracted["music"] = mus["asset_id"]
                if "transition" not in extracted and isinstance(tl_raw.get("cuts"), list) and tl_raw["cuts"]:
                    first_cut = tl_raw["cuts"][0]
                    if isinstance(first_cut, dict) and isinstance(first_cut.get("name"), str):
                        extracted["transition"] = first_cut["name"]
                if "voice" not in extracted or "speed" not in extracted:
                    for asset in tl_raw.get("assets") or []:
                        if isinstance(asset, dict) and asset.get("kind") == "audio":
                            prov = asset.get("provenance")
                            if isinstance(prov, dict):
                                if "voice" not in extracted and isinstance(prov.get("voice"), str) and prov["voice"]:
                                    extracted["voice"] = prov["voice"]
                                if "speed" not in extracted and isinstance(prov.get("speed"), (int, float)):
                                    sp = float(prov["speed"])
                                    if 0.7 <= sp <= 1.3:
                                        extracted["speed"] = sp
                                break

        nar_path = job_dir_path / "narration.json"
        if nar_path.is_file() and not nar_path.is_symlink():
            try:
                nar_raw = json.loads(nar_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                nar_raw = {}
            if isinstance(nar_raw, dict):
                if "voice" not in extracted and isinstance(nar_raw.get("voice"), str) and nar_raw["voice"]:
                    extracted["voice"] = nar_raw["voice"]
                if "speed" not in extracted and isinstance(nar_raw.get("speed"), (int, float)):
                    sp = float(nar_raw["speed"])
                    if 0.7 <= sp <= 1.3:
                        extracted["speed"] = sp

    return check_config("preset", extracted)
