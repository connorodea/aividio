"""Typed v1 binding for the existing bundled D3 bar-chart SceneSpec template."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio.graphics.scene import MAX_DURATION_S, MAX_FPS, MAX_HEIGHT, MAX_WIDTH, SceneSpec

MAX_CHART_POINTS = 8
MAX_PIXEL_FRAMES = 2_000_000_000
Label = Annotated[str, Field(strict=True, min_length=1, max_length=24)]
Color = Annotated[str, Field(strict=True, pattern=r"^#[0-9a-fA-F]{6}$")]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class BarPoint(_StrictModel):
    label: Label
    value: int = Field(strict=True, ge=0, le=1_000_000_000)


class BarChartData(_StrictModel):
    points: tuple[BarPoint, ...] = Field(min_length=1, max_length=MAX_CHART_POINTS)

    @model_validator(mode="after")
    def _validate_labels(self) -> BarChartData:
        labels = [point.label for point in self.points]
        if any(not label.strip() for label in labels) or len(set(labels)) != len(labels):
            raise ValueError("chart labels must be nonblank and unique")
        return self


class BarChartTemplate(_StrictModel):
    """A vetted template binding, not a separate timeline or renderer.

    animation_frames counts elapsed frame intervals; the final value must be
    reached on or before the last visible frame. Labels are short display text.
    """

    version: Literal["1"] = "1"
    width: int = Field(strict=True, ge=320, le=MAX_WIDTH)
    height: int = Field(strict=True, ge=240, le=MAX_HEIGHT)
    fps: int = Field(default=30, strict=True, ge=1, le=MAX_FPS)
    frame_count: int = Field(strict=True, ge=2, le=int(MAX_DURATION_S * MAX_FPS))
    animation_frames: int = Field(strict=True, ge=1)
    bar_color: Color = "#4cc9f0"
    background_color: Color = "#0b1020"

    @model_validator(mode="after")
    def _check_limits(self) -> BarChartTemplate:
        if self.width % 2 or self.height % 2:
            raise ValueError("canvas dimensions must be even")
        if self.frame_count > self.fps * MAX_DURATION_S:
            raise ValueError("chart exceeds maximum duration")
        if self.animation_frames >= self.frame_count:
            raise ValueError("chart animation must finish within the composition")
        if self.width * self.height * self.frame_count > MAX_PIXEL_FRAMES:
            raise ValueError("chart exceeds pixel-frame budget")
        return self


def compile_bar_chart(
    template: BarChartTemplate,
    data: BarChartData,
    *,
    still_frame: int | None = None,
) -> SceneSpec:
    """Bind validated integer data to D3 and reuse the normal capture clock."""
    if still_frame is not None and (type(still_frame) is not int or not 0 <= still_frame < template.frame_count):
        raise ValueError("still_frame is outside the chart")
    return SceneSpec(
        template="bar_chart_d3",
        params={
            "labels": [point.label for point in data.points],
            "values": [point.value for point in data.points],
            "duration_s": template.animation_frames / template.fps,
            "seek_offset_s": 0 if still_frame is None else still_frame / template.fps,
            "bar_color": template.bar_color,
            "background_color": template.background_color,
        },
        width=template.width,
        height=template.height,
        fps=template.fps,
        duration_s=(template.frame_count if still_frame is None else 1) / template.fps,
    )
