"""Presets and brand kits (S10): tenant-owned saved settings that fill a new job's unset options.

A preset holds production settings (template, voice, speed, visuals, transition, effects, caption look). A brand kit
holds a client's look (caption style, font, emoji, colours, logo address). Both are applied when a job is created:
the job copies the values into its own options and records {id, name, kind}, so editing or deleting a preset never
changes a job that already exists. Precedence, highest first: the request, the preset, the brand kit, the channel.

Colours and the logo address are stored and returned for clients that draw their own graphics; the caption renderer
does not read them yet.
"""

import re
import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.db import Preset

KINDS = ("preset", "brand_kit")
_HEX = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")

VoiceId = Annotated[
    str, Field(min_length=4, max_length=80, pattern=r"^([a-z][fm]_[a-z0-9]+|voicebox:[A-Za-z0-9][A-Za-z0-9_-]{0,63})$")
]


class PresetError(ValueError):
    """A preset or brand kit is invalid."""


def _known_style(v: str | None) -> str | None:
    from video_studio.caption_styles import STYLES

    if v is not None and v not in STYLES:
        raise ValueError(f"unknown caption style; choose one of {', '.join(STYLES)}")
    return v


def _known_transition(v: str | None) -> str | None:
    from video_studio.templates import TRANSITIONS

    if v is not None and v not in TRANSITIONS:
        raise ValueError(f"unknown transition; choose one of {', '.join(TRANSITIONS)}")
    return v


class PresetConfig(BaseModel):
    """Job settings a preset can hold. Each is optional; an unset key leaves the job's own default."""

    model_config = ConfigDict(extra="forbid")
    template: str | None = Field(default=None, min_length=1, max_length=60)
    voice: VoiceId | None = None
    speed: float | None = Field(default=None, ge=0.7, le=1.3, allow_inf_nan=False)
    visuals: Literal["ai", "stock"] | None = None
    transition: str | None = Field(default=None, min_length=1, max_length=60)
    effects: bool | None = None
    caption_style: str | None = None
    caption_font: uuid.UUID | None = None
    caption_emoji: bool | None = None

    _style = field_validator("caption_style")(_known_style)
    _transition = field_validator("transition")(_known_transition)

    @model_validator(mode="after")
    def _pack_transition_needs_effects(self) -> "PresetConfig":
        from video_studio.templates import PACK_TRANSITIONS

        if self.transition in PACK_TRANSITIONS and self.effects is False:
            raise ValueError(f"transition {self.transition!r} comes from the effects pack; it needs effects on")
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
