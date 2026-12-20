"""A small, explicit routing policy. Account credentials never belong in this file."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Provider = Literal[
    "youtube", "instagram", "instagram-standalone", "tiktok", "facebook", "linkedin", "linkedin-page", "x", "threads"
]


def checked_origin(value: str) -> str:
    parsed = urlparse(value)
    local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
        raise ValueError("use HTTPS for remote services; HTTP is allowed only for a local Studio")
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("service URL must not contain credentials, query parameters, or fragments")
    return value.rstrip("/")


class Editing(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    edition: str = Field(default="1", pattern=r"^[A-Za-z0-9_-]{1,32}$")
    caption_style: str = "minimal"
    whisper_model: Literal[
        "tiny", "tiny.en", "base", "base.en", "small", "small.en", "medium", "medium.en", "large-v3"
    ] = "small"
    language: str | None = Field(default="en", pattern=r"^[a-z]{2,3}$")
    remove_fillers: bool = False
    trim_silences: bool = True
    min_silence_ms: int = Field(default=1400, ge=700, le=10000)
    keep_silence_ms: int = Field(default=500, ge=200, le=3000)
    long_video: bool = True
    clip_count: int = Field(default=3, ge=0, le=10)
    clip_min_seconds: int = Field(default=20, ge=5, le=120)
    clip_max_seconds: int = Field(default=60, ge=10, le=180)
    job_timeout_seconds: int = Field(default=7200, ge=60, le=86400)

    @model_validator(mode="after")
    def bounds(self) -> Editing:
        if self.keep_silence_ms >= self.min_silence_ms:
            raise ValueError("keep_silence_ms must be below min_silence_ms")
        if self.clip_min_seconds >= self.clip_max_seconds:
            raise ValueError("clip_min_seconds must be below clip_max_seconds")
        if not self.long_video and not self.clip_count:
            raise ValueError("enable the full video, short clips, or both")
        return self


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1, max_length=80)
    integration_id: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_-]+$")
    provider: Provider
    formats: list[Literal["long", "short"]] = Field(default_factory=lambda: ["short"], min_length=1)
    mode: Literal["schedule", "now", "draft"] = "schedule"
    interval_hours: float = Field(default=24, ge=1, le=720, allow_inf_nan=False)
    delay_minutes: int = Field(default=30, ge=1, le=43200)
    max_duration_seconds: int = Field(default=180, ge=1, le=43200)
    settings: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def routing(self) -> Target:
        if len(set(self.formats)) != len(self.formats):
            raise ValueError("duplicate formats in target")
        if self.provider not in {"youtube", "facebook", "linkedin", "linkedin-page"} and "long" in self.formats:
            raise ValueError("route full videos only to YouTube, Facebook, or LinkedIn")
        if "__type" in self.settings and self.settings["__type"] != self.provider:
            raise ValueError("settings __type must match the target provider")
        return self


class CreatorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    profile: str = Field(default="connor", pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    display_name: str = Field(default="Connor O'Dea", min_length=1, max_length=100)
    timezone: str = "America/Denver"
    work_dir: str = "~/.local/share/video-studio/creator"
    inbox: str = "~/Movies/CreatorInbox"
    postiz_base_url: str = "https://api.postiz.com/public/v1"
    postiz_api_key_env: str = Field(default="VS_POSTIZ_API_KEY", pattern=r"^[A-Z][A-Z0-9_]+$")
    auto_publish: bool = True
    poll_seconds: int = Field(default=30, ge=5, le=60)
    publication_poll_seconds: int = Field(default=600, ge=60, le=86400)
    stable_seconds: int = Field(default=60, ge=10, le=3600)
    editing: Editing = Field(default_factory=Editing)
    targets: list[Target] = Field(default_factory=list)

    @field_validator("postiz_base_url")
    @classmethod
    def origin(cls, value: str) -> str:
        return checked_origin(value)

    @field_validator("timezone")
    @classmethod
    def timezone_exists(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("timezone must be a valid IANA timezone name") from exc
        return value

    @model_validator(mode="after")
    def unique_routes(self) -> CreatorConfig:
        seen: set[tuple[str, str]] = set()
        names: set[str] = set()
        for target in self.targets:
            if target.name in names:
                raise ValueError("target names must be unique")
            names.add(target.name)
            for format_name in target.formats:
                route = (target.integration_id, format_name)
                if route in seen:
                    raise ValueError("an account and format may appear only once in the routing policy")
                seen.add(route)
        return self

    @property
    def root(self) -> Path:
        return Path(self.work_dir).expanduser().resolve() / self.profile

    @property
    def editing_fingerprint(self) -> str:
        raw = json.dumps(self.editing.model_dump(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    @classmethod
    def load(cls, path: Path) -> CreatorConfig:
        return cls.model_validate_json(path.read_text(encoding="utf-8"))
