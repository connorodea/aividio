"""Canonical timeline: the single, versioned input to the renderer.

A render is a pure function of (timeline, referenced asset files). Nothing else.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

TIMELINE_VERSION = "1"


class Provenance(BaseModel):
    source: str
    license: str
    url: str | None = None
    author: str | None = None


class Asset(BaseModel):
    id: str
    kind: Literal["image", "video", "audio"]
    path: str
    sha256: str
    provenance: Provenance


class CaptionStyle(BaseModel):
    font_size: int = Field(default=68, ge=16, le=200)
    text_color: str = "#FFFFFF"
    stroke_color: str = "#000000"
    stroke_width: int = Field(default=6, ge=0, le=20)
    box_color: str | None = "#000000A0"
    max_width_ratio: float = Field(default=0.86, gt=0.2, le=1.0)
    y_ratio: float = Field(default=0.72, ge=0.0, le=1.0)


class VisualClip(BaseModel):
    type: Literal["visual"] = "visual"
    asset_id: str
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)
    motion: Literal["none", "zoom_in", "zoom_out"] = "zoom_in"


class AudioClip(BaseModel):
    type: Literal["audio"] = "audio"
    asset_id: str
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)
    gain_db: float = 0.0


class Caption(BaseModel):
    type: Literal["caption"] = "caption"
    text: str = Field(min_length=1, max_length=200)
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(gt=0)


Item = Annotated[VisualClip | AudioClip | Caption, Field(discriminator="type")]


class Timeline(BaseModel):
    version: Literal["1"] = TIMELINE_VERSION
    width: int = Field(default=1080, ge=240, le=4096)
    height: int = Field(default=1920, ge=240, le=4096)
    fps: int = Field(default=30, ge=12, le=60)
    duration_ms: int = Field(gt=0)
    assets: list[Asset]
    items: list[Item]
    caption_style: CaptionStyle = CaptionStyle()

    @model_validator(mode="after")
    def _check_refs(self) -> "Timeline":
        ids = {a.id for a in self.assets}
        if len(ids) != len(self.assets):
            raise ValueError("duplicate asset id")
        for item in self.items:
            if item.type != "caption" and item.asset_id not in ids:
                raise ValueError(f"unknown asset id {item.asset_id}")
            if item.start_ms + item.duration_ms > self.duration_ms:
                raise ValueError(f"{item.type} item ends after timeline duration")
        if self.width % 2 or self.height % 2:
            raise ValueError("width and height must be even for yuv420p")
        return self

    def visuals(self) -> list[VisualClip]:
        return sorted((i for i in self.items if i.type == "visual"), key=lambda i: i.start_ms)

    def audio(self) -> list[AudioClip]:
        return [i for i in self.items if i.type == "audio"]

    def captions(self) -> list[Caption]:
        return sorted((i for i in self.items if i.type == "caption"), key=lambda i: i.start_ms)

    def asset(self, asset_id: str) -> Asset:
        return next(a for a in self.assets if a.id == asset_id)
