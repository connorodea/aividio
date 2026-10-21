"""Canonical timeline schema and job models."""

from typing import Optional, Literal
from datetime import datetime
from pydantic import BaseModel, Field


class Resolution(BaseModel):
    width: int = Field(ge=540, le=2160)
    height: int = Field(ge=540, le=2160)


class Position(BaseModel):
    x: int = 0
    y: int = 0
    width: int
    height: int


class BaseScene(BaseModel):
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)
    type: str


class TitleCardScene(BaseScene):
    type: Literal["title_card"]
    text: str
    background_color: str = "#14213d"
    font: str = "sans-serif"
    font_size: int = 48
    text_color: str = "#ffffff"


class VideoClipScene(BaseScene):
    type: Literal["video_clip"]
    asset_id: str
    position: Position
    volume: float = Field(ge=0, le=1.0)


class AudioTrackScene(BaseScene):
    type: Literal["audio_track"]
    asset_id: str
    volume: float = Field(ge=0, le=1.0)


class CaptionScene(BaseScene):
    type: Literal["caption"]
    text: str
    position: Position
    font_size: int = 32
    text_color: str = "#ffffff"
    background_color: str = "#000000aa"
    alignment: Literal["left", "center", "right"] = "center"


Scene = TitleCardScene | VideoClipScene | AudioTrackScene | CaptionScene


class Timeline(BaseModel):
    id: str
    tenant_id: str
    version: str = "1.0"
    duration_ms: int = Field(gt=0)
    resolution: Resolution
    framerate: int = Field(ge=24, le=60)
    audio_sample_rate: int = Field(ge=44100, le=192000)
    scenes: list[Scene] = Field(min_items=1)
    created_at: datetime = Field(default_factory=datetime.utcnow)


class JobCreate(BaseModel):
    topic: str = Field(min_length=1, max_length=500)
    aspect_ratio: Literal["9:16", "16:9", "1:1"] = "9:16"


class Job(BaseModel):
    id: str
    tenant_id: str
    topic: str
    status: Literal["queued", "script_generated", "rendering", "completed", "failed", "cancelled"]
    timeline: Optional[Timeline] = None
    output_url: Optional[str] = None
    error: Optional[str] = None
    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
