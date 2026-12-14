"""Channel profiles (VS-12-002): a tenant-owned description of one YouTube channel that drives production and
publication.

A profile has numbered, immutable versions. Every edit writes a new version; a job records the profile id and the
version it was made from (Job.channel_profile_id + options["channel"]) and copies the production defaults it uses
into its own options at creation. Editing a profile therefore never changes a job that already exists.

The publishing credential is an OAuth "authorized user" JSON (refresh token + client), sealed with tenant_secrets.
It is bound to one external YouTube channel: binding asks YouTube which channel the credential belongs to and
refuses a credential for a different channel than the profile's youtube_channel_id. The sealed value is never
returned by the API or written to logs.
"""

import json
import re
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.db import ChannelProfile, ChannelProfileVersion, utcnow
from video_studio.director.models import StyleBible

SLUG = r"^[a-z0-9][a-z0-9-]{1,47}$"
# YouTube channel ids are "UC" + 22 url-safe base64 characters.
YOUTUBE_CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# The scope a binding check needs (channels.list mine=true); youtube.upload alone cannot read the channel id.
READONLY_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"

Text = Annotated[str, Field(min_length=1, max_length=500)]


class ChannelError(ValueError):
    """A channel profile or its credential is invalid."""


class Series(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    title: str = Field(min_length=1, max_length=120)
    brief: str = Field(default="", max_length=1000)


class Cadence(BaseModel):
    """When new videos go out, in the channel's own timezone. Times are local wall-clock "HH:MM"."""

    model_config = ConfigDict(extra="forbid")
    days: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = Field(default_factory=list, max_length=7)
    times: list[str] = Field(default_factory=list, max_length=6)

    @field_validator("times")
    @classmethod
    def _hhmm(cls, v: list[str]) -> list[str]:
        for position, t in enumerate(v, 1):
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
                # The message names the position, never the value: a mistyped entry may be a secret.
                raise ValueError(f"time {position} must be HH:MM (24 h)")
        return sorted(set(v))

    @field_validator("days")
    @classmethod
    def _order(cls, v: list[str]) -> list[str]:
        return sorted(set(v), key=WEEKDAYS.index)


class SpendLimits(BaseModel):
    """US dollars. None means no channel-level limit (the plan's own quotas still apply)."""

    model_config = ConfigDict(extra="forbid")
    per_video_usd: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    per_period_usd: float | None = Field(default=None, ge=0, le=10000, allow_inf_nan=False)
    period: Literal["day", "week", "month"] = "month"


class Disclosures(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # YouTube's "altered or synthetic content" flag (status.containsSyntheticMedia).
    synthetic_media: bool = True
    made_for_kids: bool = False
    # Text added to every description, e.g. an affiliate or sponsorship disclosure. Never inferred.
    description_notice: str = Field(default="", max_length=500)


class ChannelConfig(BaseModel):
    """Everything a profile version says about the channel. Unknown keys are rejected so typos do not vanish."""

    model_config = ConfigDict(extra="forbid")
    audience: str = Field(default="", max_length=500)
    niche: str = Field(default="", max_length=200)
    language: str = Field(default="en", pattern=r"^[a-z]{2,3}(-[A-Z]{2})?$")
    tone: str = Field(default="", max_length=200)
    series: list[Series] = Field(default_factory=list, max_length=20)
    # Production defaults copied into each job unless the request sets them (same rules as POST /v1/jobs).
    template: str | None = None
    voice: str | None = Field(
        default=None,
        pattern=(
            r"^([a-z][fm]_[a-z0-9]+|voicebox:[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
            r"|custom:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
        ),
    )
    speed: float | None = Field(default=None, ge=0.7, le=1.3, allow_inf_nan=False)
    caption_style: str | None = None
    transition: str | None = None
    music: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    music_gain_db: float | None = Field(default=None, ge=-48.0, le=0.0, allow_inf_nan=False)
    brand_kit_id: uuid.UUID | None = None
    visual_style: str = Field(default="", max_length=500)
    style_bible: StyleBible | None = None
    video_style: str | None = Field(default=None, min_length=2, max_length=64)
    section_template: str | None = Field(default=None, min_length=2, max_length=64)
    format: Literal["short", "long"] = "short"
    duration_s: int = Field(default=45, ge=10, le=1800)
    target_duration_min_s: int | None = Field(default=None, ge=10, le=1800)
    target_duration_max_s: int | None = Field(default=None, ge=10, le=1800)
    research_sources: list[HttpUrl] = Field(default_factory=list, max_length=50)
    restrictions: list[Text] = Field(default_factory=list, max_length=50)
    calls_to_action: list[Text] = Field(default_factory=list, max_length=10)
    disclosures: Disclosures = Field(default_factory=Disclosures)
    timezone: str = "UTC"
    cadence: Cadence = Field(default_factory=Cadence)
    spend: SpendLimits = Field(default_factory=SpendLimits)

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        if v not in available_timezones() and v != "UTC":
            raise ValueError("timezone must be an IANA name such as America/Denver")
        try:
            ZoneInfo(v)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("timezone must be an IANA name such as America/Denver") from exc
        return v

    @field_validator("template")
    @classmethod
    def _template(cls, v: str | None) -> str | None:
        from video_studio.templates import TEMPLATES

        if v is not None and v not in TEMPLATES:
            raise ValueError(f"unknown template; choose one of {', '.join(TEMPLATES)}")
        return v

    @field_validator("caption_style")
    @classmethod
    def _caption_style(cls, v: str | None) -> str | None:
        from video_studio.caption_presets import is_known_caption_style
        from video_studio.caption_styles import STYLES

        if v is not None and v not in STYLES and not is_known_caption_style(v):
            raise ValueError(f"unknown caption style; choose one of {', '.join(STYLES)}")
        return v

    @field_validator("transition")
    @classmethod
    def _transition(cls, v: str | None) -> str | None:
        from video_studio.templates import TRANSITIONS

        if v is not None and v not in TRANSITIONS:
            raise ValueError(f"unknown transition; choose one of {', '.join(TRANSITIONS)}")
        return v

    @field_validator("video_style")
    @classmethod
    def _video_style(cls, v: str | None) -> str | None:
        from video_studio.video_style_presets import is_known_video_style

        if v is not None and not is_known_video_style(v):
            raise ValueError(f"unknown video_style {v!r}")
        return v

    @field_validator("section_template")
    @classmethod
    def _section_template(cls, v: str | None) -> str | None:
        from video_studio.section_templates import get_section_template

        if v is not None:
            return get_section_template(v).name
        return v

    @model_validator(mode="after")
    def _limits(self) -> "ChannelConfig":
        s = self.spend
        if s.per_video_usd is not None and s.per_period_usd is not None and s.per_video_usd > s.per_period_usd:
            raise ValueError("spend.per_video_usd cannot be larger than spend.per_period_usd")
        if (
            self.target_duration_min_s is not None
            and self.target_duration_max_s is not None
            and self.target_duration_min_s > self.target_duration_max_s
        ):
            raise ValueError("target_duration_min_s cannot be larger than target_duration_max_s")
        if len({x.key for x in self.series}) != len(self.series):
            raise ValueError("series keys must be unique")
        return self

    def job_defaults(self) -> dict:
        """The production options a new job inherits (only the ones the profile sets)."""
        opts = {
            "voice": self.voice,
            "speed": self.speed,
            "caption_style": self.caption_style,
            "transition": self.transition,
            "music": self.music,
            "brand_kit_id": self.brand_kit_id,
            "video_style": self.video_style,
            "section_template": self.section_template,
        }
        return {k: v for k, v in opts.items() if v is not None}


def check_channel_id(value: str | None) -> str | None:
    if value is not None and not YOUTUBE_CHANNEL_ID.fullmatch(value):
        raise ChannelError("youtube_channel_id must look like UC followed by 22 letters, digits, - or _")
    return value


def owned(db: Session, tenant_id: uuid.UUID, profile_id: uuid.UUID, *, lock: bool = False) -> ChannelProfile | None:
    q = select(ChannelProfile).where(ChannelProfile.id == profile_id, ChannelProfile.tenant_id == tenant_id)
    if lock:
        q = q.with_for_update()
    return db.execute(q).scalar_one_or_none()


def current_version(db: Session, profile: ChannelProfile) -> ChannelProfileVersion:
    return db.execute(
        select(ChannelProfileVersion).where(
            ChannelProfileVersion.profile_id == profile.id, ChannelProfileVersion.version == profile.version
        )
    ).scalar_one()


def create(
    db: Session, tenant_id: uuid.UUID, slug: str, name: str, config: ChannelConfig, youtube_channel_id: str | None
) -> ChannelProfile:
    profile = ChannelProfile(
        tenant_id=tenant_id, slug=slug, name=name, youtube_channel_id=check_channel_id(youtube_channel_id), version=1
    )
    db.add(profile)
    db.flush()
    db.add(ChannelProfileVersion(profile_id=profile.id, version=1, config=config.model_dump(mode="json")))
    db.flush()
    return profile


def update(
    db: Session,
    profile: ChannelProfile,
    *,
    name: str | None = None,
    config: ChannelConfig | None = None,
    youtube_channel_id: str | None = None,
    set_channel_id: bool = False,
) -> ChannelProfile:
    """Apply an edit. A config change writes version N+1; the old version row stays for the jobs that used it.
    Changing the external channel drops the bound credential, because it belonged to the old channel."""
    if name is not None:
        profile.name = name
    if set_channel_id and youtube_channel_id != profile.youtube_channel_id:
        profile.youtube_channel_id = check_channel_id(youtube_channel_id)
        profile.credential_sealed = None
        profile.credential_channel_id = None
        profile.credential_bound_at = None
    if config is not None:
        latest = current_version(db, profile)
        new = config.model_dump(mode="json")
        if new != latest.config:
            profile.version += 1
            db.add(ChannelProfileVersion(profile_id=profile.id, version=profile.version, config=new))
    profile.updated_at = utcnow()
    db.flush()
    return profile


# Returns the external channel id the credential can act for. Injected in tests; see youtube.channel_id_for.
ChannelLookup = Callable[[dict], str]


def bind_credential(
    db: Session,
    signing_secret: str,
    profile: ChannelProfile,
    authorized_user: dict,
    lookup: ChannelLookup,
) -> None:
    """Seal and store a credential, but only after YouTube says it belongs to this profile's channel."""
    from video_studio.tenant_secrets import seal

    if profile.youtube_channel_id is None:
        raise ChannelError("set the profile's youtube_channel_id before connecting a credential")
    missing = {"client_id", "client_secret", "refresh_token"} - authorized_user.keys()
    if missing:
        raise ChannelError(f"credential is missing {', '.join(sorted(missing))}")
    actual = lookup(authorized_user)
    if actual != profile.youtube_channel_id:
        # Name only the expected id: the other channel's id is the caller's own data, but keep errors minimal.
        raise ChannelError(f"this credential is not for channel {profile.youtube_channel_id}")
    profile.credential_sealed = seal(signing_secret, profile.tenant_id, json.dumps(authorized_user))
    profile.credential_channel_id = actual
    profile.credential_bound_at = utcnow()
    profile.updated_at = utcnow()
    db.flush()


def open_credential(signing_secret: str, profile: ChannelProfile) -> dict:
    """The bound credential, re-checked against the profile's channel so a stale binding is never used."""
    from video_studio.tenant_secrets import open_

    if not profile.credential_sealed or profile.credential_channel_id is None:
        raise ChannelError("this channel profile has no connected credential")
    if profile.credential_channel_id != profile.youtube_channel_id:
        raise ChannelError("the connected credential is for a different channel; connect it again")
    return json.loads(open_(signing_secret, profile.tenant_id, profile.credential_sealed))


def job_snapshot(profile: ChannelProfile, version: ChannelProfileVersion) -> dict:
    """What a job stores about the profile it was made from. Destination is fixed here, at creation."""
    return {
        "id": str(profile.id),
        "slug": profile.slug,
        "version": version.version,
        "youtube_channel_id": profile.youtube_channel_id,
    }


def describe_binding(profile: ChannelProfile) -> dict:
    bound = bool(profile.credential_sealed) and profile.credential_channel_id == profile.youtube_channel_id
    out: dict = {"connected": bound}
    if bound and isinstance(profile.credential_bound_at, datetime):
        out["bound_at"] = profile.credential_bound_at
    return out
