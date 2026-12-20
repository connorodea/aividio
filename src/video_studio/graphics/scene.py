"""Scene description for the headless graphics renderer (UPS-681).

A scene is either a raw HTML document or one of the bundled templates with JSON parameters. Limits are enforced
here, before any browser or ffmpeg process starts.
"""

from __future__ import annotations

import json
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

MAX_WIDTH = 3840
MAX_HEIGHT = 2160
MAX_FPS = 60
MAX_DURATION_S = 120.0
MAX_HTML_CHARS = 1_000_000
MAX_PARAMS_BYTES = 64 * 1024

TemplateName = Literal[
    "bar_chart_d3",
    "counter",
    "three_title",
    "math_explainer",
    "filmstyles",
    "pixelfx",
    "kinetic_text",
    "diagram",
]
TEMPLATE_NAMES: frozenset[str] = frozenset(get_args(TemplateName))


class SceneSpec(BaseModel):
    """What to render. Exactly one of ``html`` or ``template`` must be set."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    html: str | None = Field(default=None, max_length=MAX_HTML_CHARS)
    template: TemplateName | None = None
    params: dict[str, JsonValue] = Field(default_factory=dict)
    width: int = Field(ge=2, le=MAX_WIDTH)
    height: int = Field(ge=2, le=MAX_HEIGHT)
    fps: int = Field(ge=1, le=MAX_FPS)
    duration_s: float = Field(gt=0, le=MAX_DURATION_S)
    transparent: bool = False

    @field_validator("width", "height")
    @classmethod
    def _even(cls, value: int) -> int:
        # yuv420p (H.264) subsamples chroma 2x2, so odd sizes cannot be encoded.
        if value % 2:
            raise ValueError("width and height must be even for yuv420p output")
        return value

    @field_validator("params")
    @classmethod
    def _params_size(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if len(json.dumps(value).encode()) > MAX_PARAMS_BYTES:
            raise ValueError(f"params exceed {MAX_PARAMS_BYTES} bytes")
        return value

    @model_validator(mode="after")
    def _one_source(self) -> SceneSpec:
        if (self.html is None) == (self.template is None):
            raise ValueError("set exactly one of html or template")
        if self.html is not None and self.params:
            raise ValueError("params only apply to templates")
        return self

    @property
    def frame_count(self) -> int:
        return max(1, round(self.duration_s * self.fps))
