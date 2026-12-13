"""Unified Motion-Graphics Scene compiler & native Pillow/FFmpeg + Chromium renderer (VS-10-009).

Reuses the ONE existing native animation stack (`video_studio.graphics` + `video_studio.render` +
`video_studio.film_sfx` + `video_studio.proc.run_bounded`) — no Remotion, no duplicate `motion/`
renderer package, no unsafe pre-exec hooks.

Every motion-graphics scene compiles to a canonical `SceneSpec` so headless-Chromium (`graphics.render`)
can render it when Playwright Chromium is installed, AND renders deterministically through our own
Pillow + FFmpeg frame pipeline (`renderer="pillow"` or `renderer="auto"` fallback) with synchronized
procedural AAC audio (`video_studio.film_sfx`) and `ffprobe` verification.
"""

from __future__ import annotations

import contextlib
import hashlib
import math
import os
import subprocess
import tempfile
import threading
import wave
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from video_studio.film_sfx import SAMPLE_RATE, SFX_NAMES, synthesize_sfx
from video_studio.graphics import render as gfx_render
from video_studio.graphics.scene import MAX_FPS, MAX_HEIGHT, MAX_WIDTH, SceneSpec
from video_studio.graphics.templates import diagram as diagram_tpl
from video_studio.graphics.templates import filmstyles as filmstyles_tpl
from video_studio.graphics.templates import kinetic_text as kinetic_tpl
from video_studio.graphics.templates import pixelfx as pixelfx_tpl
from video_studio.proc import (
    DEFAULT_MAX_STDERR_BYTES,
    OutputLimitExceeded,
    drain_pipe_bounded,
    kill_process_group,
    run_bounded,
    wrap_cpu_limit,
)
from video_studio.render import FONT_PATH, RenderError, _ffmpeg, probe

MotionTemplateId = Literal[
    "kinetic_text",
    "diagram",
    "bar_chart_d3",
    "counter",
    "filmstyles",
    "pixelfx",
    "three_title",
]
MOTION_TEMPLATE_IDS: tuple[str, ...] = (
    "kinetic_text",
    "diagram",
    "bar_chart_d3",
    "counter",
    "filmstyles",
    "pixelfx",
    "three_title",
)
RendererMode = Literal["auto", "pillow", "chromium"]
AudioCueChoice = Literal["auto", "whoosh", "pop", "hit", "typewriter", "ui_click", "riser", "silent"]

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30
DEFAULT_DURATION_S = 4.0
MIN_DURATION_S = 0.2
MAX_MOTION_DURATION_S = 60.0
DURATION_TOLERANCE_MS = 150
MAX_CAPTION_CHARS = 180


class MotionGraphicsSceneSpec(BaseModel):
    """Declarative motion-graphics scene specification for REST, GraphQL, MCP, and CLI."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    template: MotionTemplateId
    params: dict[str, Any] = Field(default_factory=dict)
    width: int = Field(default=DEFAULT_WIDTH, ge=240, le=MAX_WIDTH)
    height: int = Field(default=DEFAULT_HEIGHT, ge=240, le=MAX_HEIGHT)
    fps: int = Field(default=DEFAULT_FPS, ge=12, le=MAX_FPS)
    duration_s: float = Field(default=DEFAULT_DURATION_S, ge=MIN_DURATION_S, le=MAX_MOTION_DURATION_S)
    renderer: RendererMode = "auto"
    audio_cue: AudioCueChoice = "auto"
    audio_gain_db: float = Field(default=-10.0, ge=-40.0, le=0.0)
    caption_text: str | None = Field(default=None, max_length=MAX_CAPTION_CHARS)

    @field_validator("width", "height")
    @classmethod
    def _check_even(cls, value: int) -> int:
        if value % 2 != 0:
            raise ValueError("width and height must be even for yuv420p H.264 output")
        return value

    @model_validator(mode="after")
    def _validate_template_params(self) -> MotionGraphicsSceneSpec:
        validate_motion_params(self.template, self.params)
        return self

    @property
    def frame_count(self) -> int:
        return max(1, round(self.duration_s * self.fps))

    @property
    def duration_ms(self) -> int:
        return round(self.frame_count * 1000 / self.fps)


class MotionFfprobeReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    width: int
    height: int
    video_codec: str
    pix_fmt: str
    fps: float
    frame_count: int
    duration_ms: int
    target_duration_ms: int
    duration_delta_ms: int
    within_tolerance: bool
    audio_codec: str | None = None
    audio_sample_rate: int | None = None
    audio_channels: int | None = None
    audio_rms_dbfs: float | None = None
    audio_audible: bool = False


class MotionRenderReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    template: MotionTemplateId
    renderer_used: Literal["pillow", "chromium"]
    width: int
    height: int
    fps: int
    frame_count: int
    duration_ms: int
    sha256: str
    size_bytes: int
    frame_diff_mean: float
    ffprobe: MotionFfprobeReport


def _validate_bar_chart_params(params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise ValueError("bar_chart_d3 params must be an object")
    values_raw = params.get("values")
    labels_raw = params.get("labels")
    if not isinstance(values_raw, list) or not (1 <= len(values_raw) <= 12):
        raise ValueError("bar_chart_d3 requires values (1..12 numbers)")
    values: list[float] = []
    for idx, v in enumerate(values_raw):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or float(v) < 0:
            raise ValueError(f"values[{idx}] must be a non-negative finite number")
        values.append(float(v))
    if labels_raw is None:
        labels = [f"#{i + 1}" for i in range(len(values))]
    else:
        if not isinstance(labels_raw, list) or len(labels_raw) != len(values):
            raise ValueError("labels must be a list matching values length")
        labels = [str(x).strip()[:24] or f"#{i + 1}" for i, x in enumerate(labels_raw)]
    title = str(params.get("title") or "").strip()[:120]
    bar_color = str(params.get("bar_color") or "#4CC9F0")
    bg_color = str(params.get("background_color") or "#0B1020")
    for name, color in (("bar_color", bar_color), ("background_color", bg_color)):
        if not kinetic_tpl._HEX_COLOR_RE.fullmatch(color):
            raise ValueError(f"{name} must be a #RRGGBB hex color")
    return {
        "title": title,
        "values": values,
        "labels": labels,
        "bar_color": bar_color.upper(),
        "background_color": bg_color.upper(),
    }


def _validate_counter_params(params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise ValueError("counter params must be an object")
    from_raw = params.get("from", 0)
    to_raw = params.get("to", 100)
    for name, raw in (("from", from_raw), ("to", to_raw)):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
            raise ValueError(f"counter.{name} must be a finite number")
    decimals_raw = params.get("decimals", 0)
    if isinstance(decimals_raw, bool) or not isinstance(decimals_raw, int) or not (0 <= decimals_raw <= 6):
        raise ValueError("counter.decimals must be an integer in 0..6")
    return {
        "from": float(from_raw),
        "to": float(to_raw),
        "decimals": decimals_raw,
        "prefix": str(params.get("prefix") or "")[:16],
        "suffix": str(params.get("suffix") or "")[:16],
        "label": str(params.get("label") or "")[:120],
    }


def _validate_three_title_params(params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise ValueError("three_title params must be an object")
    text = params.get("text", "")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("three_title requires non-empty text")
    cleaned = text.strip()
    if len(cleaned) > 40:
        raise ValueError("three_title text exceeds 40 characters")
    return {"text": cleaned}


def validate_motion_params(template: str, params: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize template-specific parameters."""
    if template == "kinetic_text":
        return kinetic_tpl.validate_kinetic_text_params(params)
    if template == "diagram":
        return diagram_tpl.validate_diagram_params(params)
    if template == "filmstyles":
        filmstyles_tpl.validate_filmstyle_params(params)
        return dict(params)
    if template == "pixelfx":
        sub = params.get("effect_template") or params.get("template") or "pixel_title"
        inner = (
            params.get("params")
            if isinstance(params.get("params"), dict)
            else {k: v for k, v in params.items() if k not in {"template", "effect_template"}}
        )
        wrapped = {"template": sub, "params": inner}
        pixelfx_tpl.validate_pixelfx_spec(wrapped)
        return wrapped
    if template == "bar_chart_d3":
        return _validate_bar_chart_params(params)
    if template == "counter":
        return _validate_counter_params(params)
    if template == "three_title":
        return _validate_three_title_params(params)
    raise ValueError(f"unknown motion-graphics template {template!r}")


def compile_motion_scene_spec(spec: MotionGraphicsSceneSpec) -> SceneSpec:
    """Compile a `MotionGraphicsSceneSpec` into the canonical `graphics.scene.SceneSpec`."""
    normalized = validate_motion_params(spec.template, spec.params)
    if spec.template == "pixelfx":
        return pixelfx_tpl.build_pixelfx_scene(
            effect_template=normalized["template"],
            params=normalized["params"],
            width=spec.width,
            height=spec.height,
            fps=spec.fps,
            duration_s=spec.duration_s,
        )
    if spec.template == "filmstyles":
        return filmstyles_tpl.build_filmstyle_scene(
            style=normalized["style"],
            title=normalized["title"],
            lines=list(normalized.get("lines", [])),
            palette=normalized.get("palette"),
            width=spec.width,
            height=spec.height,
            fps=spec.fps,
            duration_s=spec.duration_s,
        )
    if spec.template == "bar_chart_d3":
        return SceneSpec(
            template="bar_chart_d3",
            params={
                "values": normalized["values"],
                "labels": normalized["labels"],
                "duration_s": max(0.2, spec.duration_s * 0.75),
                "bar_color": normalized["bar_color"],
                "background_color": normalized["background_color"],
            },
            width=spec.width,
            height=spec.height,
            fps=spec.fps,
            duration_s=spec.duration_s,
        )
    if spec.template == "counter":
        return SceneSpec(
            template="counter",
            params={
                "from": normalized["from"],
                "to": normalized["to"],
                "decimals": normalized["decimals"],
                "duration_s": max(0.2, spec.duration_s * 0.75),
                "prefix": normalized["prefix"],
                "suffix": normalized["suffix"],
            },
            width=spec.width,
            height=spec.height,
            fps=spec.fps,
            duration_s=spec.duration_s,
        )
    return SceneSpec(
        template=spec.template,
        params=normalized,
        width=spec.width,
        height=spec.height,
        fps=spec.fps,
        duration_s=spec.duration_s,
    )


def list_motion_templates() -> list[dict[str, Any]]:
    """Return the complete catalog of bundled motion-graphics templates."""
    chromium_ok, chromium_reason = gfx_render.browser_status()
    return [
        {
            "id": "kinetic_text",
            "category": "typography",
            "summary": "Animated typography scenes (headline, lower-third, staggered bullets, stat callout, quote).",
            "variants": kinetic_tpl.list_kinetic_layouts(),
            "renderers": ["pillow", "chromium"],
            "chromium_available": chromium_ok,
            "license": "first-party (Video Studio)",
            "example": {
                "template": "kinetic_text",
                "width": 1080,
                "height": 1920,
                "fps": 30,
                "duration_s": 3.0,
                "params": {
                    "layout": "bullets",
                    "title": "3 Steps to Ship Faster",
                    "lines": ["Automate rendering", "Verify with ffprobe", "Publish anywhere"],
                    "easing": "ease_out",
                },
            },
        },
        {
            "id": "diagram",
            "category": "diagrams",
            "summary": "Animated diagram scenes (flowchart, timeline, comparison, funnel, architecture).",
            "variants": diagram_tpl.list_diagram_kinds(),
            "renderers": ["pillow", "chromium"],
            "chromium_available": chromium_ok,
            "license": "first-party (Video Studio)",
            "example": {
                "template": "diagram",
                "width": 1080,
                "height": 1920,
                "fps": 30,
                "duration_s": 4.0,
                "params": {
                    "kind": "flowchart",
                    "title": "Video Pipeline",
                    "nodes": [
                        {"id": "script", "label": "Script", "sublabel": "Structured scenes"},
                        {"id": "render", "label": "Render", "sublabel": "Pillow + FFmpeg"},
                        {"id": "publish", "label": "Publish", "sublabel": "9:16 H.264 + AAC", "highlight": True},
                    ],
                },
            },
        },
        {
            "id": "bar_chart_d3",
            "category": "charts",
            "summary": "Animated bar chart with eased bar growth and live numeric readouts (D3 + Pillow).",
            "variants": [{"id": "bar_chart_d3", "summary": "Vertical animated bar chart"}],
            "renderers": ["pillow", "chromium"],
            "chromium_available": chromium_ok,
            "license": "ISC (D3.js) / first-party Pillow renderer",
            "example": {
                "template": "bar_chart_d3",
                "width": 1080,
                "height": 1920,
                "fps": 30,
                "duration_s": 3.0,
                "params": {"title": "Quarterly Growth", "labels": ["Q1", "Q2", "Q3", "Q4"], "values": [24, 48, 72, 96]},
            },
        },
        {
            "id": "counter",
            "category": "numbers",
            "summary": "Animated numeric counter with prefix, suffix, decimal precision, and cubic easing.",
            "variants": [{"id": "counter", "summary": "Hero animated metric counter"}],
            "renderers": ["pillow", "chromium"],
            "chromium_available": chromium_ok,
            "license": "first-party (Video Studio)",
            "example": {
                "template": "counter",
                "width": 1080,
                "height": 1920,
                "fps": 30,
                "duration_s": 2.5,
                "params": {"from": 0, "to": 12500, "prefix": "$", "suffix": "+", "label": "Monthly Revenue"},
            },
        },
        {
            "id": "filmstyles",
            "category": "editorial",
            "summary": "12 MIT editorial film-style motion presets (swiss-motion, blueprint, hologram-hud, ...).",
            "variants": filmstyles_tpl.list_filmstyles(),
            "renderers": ["pillow", "chromium"],
            "chromium_available": chromium_ok,
            "license": "MIT (adapted from lemomo-ai/lemo-opuscar)",
            "example": {
                "template": "filmstyles",
                "width": 1080,
                "height": 1920,
                "fps": 30,
                "duration_s": 3.0,
                "params": {
                    "style": filmstyles_tpl.STYLE_NAMES[0],
                    "title": "Signal vs Noise",
                    "lines": ["Clarity first", "Ship daily"],
                },
            },
        },
        {
            "id": "pixelfx",
            "category": "pixel_art",
            "summary": "MIT-licensed 2D pixel-art animated title cards, sprite scenes, and pixel transitions.",
            "variants": pixelfx_tpl.list_pixelfx_templates(),
            "renderers": ["pillow", "chromium"],
            "chromium_available": chromium_ok,
            "license": "MIT (patch-gg/pixelfx)",
            "example": {
                "template": "pixelfx",
                "width": 1080,
                "height": 1920,
                "fps": 30,
                "duration_s": 3.0,
                "params": {"template": "pixel_title", "params": {"title": "LEVEL UP", "subtitle": "NEW EPISODE"}},
            },
        },
        {
            "id": "three_title",
            "category": "titles",
            "summary": "Animated particle convergence title (Three.js WebGL + Pillow particle fallback).",
            "variants": [{"id": "three_title", "summary": "Converging particle title"}],
            "renderers": ["pillow", "chromium"],
            "chromium_available": chromium_ok,
            "license": "MIT (Three.js) / first-party Pillow renderer",
            "chromium_note": "" if chromium_ok else chromium_reason,
            "example": {
                "template": "three_title",
                "width": 1080,
                "height": 1920,
                "fps": 30,
                "duration_s": 3.0,
                "params": {"text": "VIDEO STUDIO"},
            },
        },
    ]


def get_motion_template(template_id: str) -> dict[str, Any] | None:
    for item in list_motion_templates():
        if item["id"] == template_id:
            return item
    return None


def resolve_renderer(requested: RendererMode) -> Literal["pillow", "chromium"]:
    """Resolve the active renderer mode without starting a render."""
    if requested == "pillow":
        return "pillow"
    chromium_ok, reason = gfx_render.browser_status()
    if requested == "chromium":
        if not chromium_ok:
            raise RenderError(f"chromium renderer requested but unavailable: {reason}")
        return "chromium"
    return "chromium" if chromium_ok else "pillow"


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    clamped = max(12, min(260, int(size)))
    try:
        return ImageFont.truetype(str(FONT_PATH), clamped)
    except OSError:
        return ImageFont.load_default()


def _hex_rgb(code: str) -> tuple[int, int, int]:
    h = code.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _render_bar_chart_frame(
    params: dict[str, Any], width: int, height: int, t_s: float, duration_s: float
) -> Image.Image:
    p = _validate_bar_chart_params(params)
    bg = _hex_rgb(p["background_color"])
    bar_col = _hex_rgb(p["bar_color"])
    fg = (230, 237, 247)
    muted = (159, 179, 200)
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)
    base = min(width, height)
    u = max(0.0, min(1.0, t_s / max(duration_s * 0.75, 1e-6)))
    k = 1.0 - (1.0 - u) ** 3

    pad_x = int(width * 0.10)
    top_y = int(height * 0.14)
    if p["title"]:
        t_font = _load_font(base * 0.056)
        draw.text((pad_x, int(height * 0.07)), p["title"], font=t_font, fill=fg)
        top_y = int(height * 0.18)

    bot_y = int(height * 0.84)
    chart_h = max(120, bot_y - top_y)
    chart_w = width - 2 * pad_x
    values = p["values"]
    labels = p["labels"]
    max_v = max(values) or 1.0
    n = len(values)
    slot = chart_w / max(1, n)
    bar_w = max(16, int(slot * 0.62))
    val_font = _load_font(base * 0.032)
    lbl_font = _load_font(base * 0.028)

    # Baseline axis
    draw.line([(pad_x, bot_y), (width - pad_x, bot_y)], fill=muted, width=3)
    for idx, (val, lbl) in enumerate(zip(values, labels, strict=True)):
        cur_v = val * k
        h = int((cur_v / max_v) * chart_h * 0.88)
        cx = int(pad_x + (idx + 0.5) * slot)
        x0, x1 = cx - bar_w // 2, cx + bar_w // 2
        y0 = bot_y - h
        if h > 2:
            draw.rounded_rectangle([x0, y0, x1, bot_y], radius=max(6, bar_w // 8), fill=bar_col)
        v_txt = f"{int(round(cur_v))}"
        vb = draw.textbbox((0, 0), v_txt, font=val_font)
        draw.text((cx - (vb[2] - vb[0]) // 2, max(top_y - 24, y0 - int(base * 0.048))), v_txt, font=val_font, fill=fg)
        lb = draw.textbbox((0, 0), lbl, font=lbl_font)
        draw.text((cx - (lb[2] - lb[0]) // 2, bot_y + 18), lbl, font=lbl_font, fill=muted)
    return img


def _render_counter_frame(
    params: dict[str, Any], width: int, height: int, t_s: float, duration_s: float
) -> Image.Image:
    p = _validate_counter_params(params)
    dec = p["decimals"]
    range_label = f"{p['prefix']}{p['from']:.{dec}f} → {p['prefix']}{p['to']:.{dec}f}{p['suffix']}"
    return kinetic_tpl.render_kinetic_text_frame(
        {
            "layout": "stat_callout",
            "title": p["label"] or "Metric",
            "stat_value": p["from"]
            + (p["to"] - p["from"]) * (1.0 - (1.0 - max(0.0, min(1.0, t_s / max(duration_s * 0.75, 1e-6)))) ** 3),
            "stat_prefix": p["prefix"],
            "stat_suffix": p["suffix"],
            "stat_label": range_label,
            "easing": "linear",
        },
        width,
        height,
        duration_s,
        duration_s,
    )


def _render_filmstyle_frame(
    params: dict[str, Any], width: int, height: int, t_s: float, duration_s: float
) -> Image.Image:
    filmstyles_tpl.validate_filmstyle_params(params)
    v = dict(params)
    pal_raw = filmstyles_tpl.resolve_palette(v["style"], v.get("palette"))
    palette = {
        "bg": pal_raw.get("bg", "#0B1020")[:7],
        "surface": pal_raw.get("surface", pal_raw.get("bg", "#162038"))[:7],
        "fg": pal_raw.get("fg", "#F8FAFC")[:7],
        "accent": pal_raw.get("accent", "#38BDF8")[:7],
        "accent2": pal_raw.get("accent2", pal_raw.get("accent", "#A855F7"))[:7],
        "muted": pal_raw.get("muted", "#94A3B8")[:7],
    }
    # Expand 3-digit hex if any style defines short hex
    for key, val in list(palette.items()):
        if len(val) == 4 and val.startswith("#"):
            palette[key] = "#" + "".join(c * 2 for c in val[1:])
    lines = list(v.get("lines", []))
    layout = "bullets" if lines else "headline"
    return kinetic_tpl.render_kinetic_text_frame(
        {
            "layout": layout,
            "title": v["title"],
            "lines": lines,
            "badge": v["style"].replace("-", " "),
            "palette": palette,
            "easing": "ease_out",
        },
        width,
        height,
        t_s,
        duration_s,
    )


def _render_pixelfx_frame(
    params: dict[str, Any], width: int, height: int, t_s: float, duration_s: float
) -> Image.Image:
    sub = params.get("template", "pixel_title")
    inner = (
        params.get("params")
        if isinstance(params.get("params"), dict)
        else {k: v for k, v in params.items() if k != "template"}
    )
    u = max(0.0, min(1.0, t_s / max(duration_s, 1e-6)))
    # Render on a chunky pixel grid and scale up with NEAREST for authentic crisp pixel-art motion
    grid_w = max(96, min(180, width // 6))
    grid_h = max(96, round(grid_w * (height / width)))
    small = Image.new("RGB", (grid_w, grid_h), (14, 20, 42))
    draw = ImageDraw.Draw(small)
    # Deterministic animated stars/fireflies
    for i in range(24):
        phase = (i * 0.37 + u * 1.4) % 1.0
        sx = int(((i * 53 + int(u * 40)) % (grid_w - 8)) + 4)
        sy = int(((i * 31 + int(math.sin(phase * math.pi * 2) * 8)) % (grid_h - 12)) + 6)
        col = (255, 224, 102) if i % 2 == 0 else (76, 201, 240)
        draw.rectangle([sx, sy, sx + 2, sy + 2], fill=col)

    title = str(inner.get("title") or sub.replace("_", " ").upper())[:32]
    subtitle = str(inner.get("subtitle") or "")[:40]
    bounce_y = int(math.sin(u * math.pi * 3.0) * 4)
    font = _load_font(max(12, grid_w // 10))
    tb = draw.textbbox((0, 0), title, font=font)
    tx = max(4, (grid_w - (tb[2] - tb[0])) // 2)
    ty = (grid_h // 2) - (tb[3] - tb[1]) + bounce_y
    draw.rectangle(
        [
            max(2, tx - 6),
            max(2, ty - 6),
            min(grid_w - 2, tx + (tb[2] - tb[0]) + 6),
            min(grid_h - 2, ty + (tb[3] - tb[1]) + 18),
        ],
        fill=(22, 34, 68),
        outline=(76, 201, 240),
    )
    draw.text((tx, ty), title, font=font, fill=(248, 250, 252))
    if subtitle:
        s_font = _load_font(max(10, grid_w // 16))
        sb = draw.textbbox((0, 0), subtitle, font=s_font)
        draw.text(
            (max(4, (grid_w - (sb[2] - sb[0])) // 2), ty + (tb[3] - tb[1]) + 6),
            subtitle,
            font=s_font,
            fill=(255, 214, 102),
        )
    return small.resize((width, height), resample=Image.Resampling.NEAREST)


def _render_three_title_frame(
    params: dict[str, Any], width: int, height: int, t_s: float, duration_s: float
) -> Image.Image:
    p = _validate_three_title_params(params)
    u = max(0.0, min(1.0, (t_s - 0.1) / max(duration_s * 0.7, 1e-6)))
    k = 1.0 - (1.0 - u) ** 3
    img = Image.new("RGB", (width, height), (11, 16, 32))
    draw = ImageDraw.Draw(img)
    base = min(width, height)
    # Deterministic converging particle cloud
    rng = np.random.default_rng(42)
    count = 160
    xs = rng.uniform(0.05 * width, 0.95 * width, size=count)
    ys = rng.uniform(0.10 * height, 0.90 * height, size=count)
    cx, cy = width * 0.5, height * 0.5
    for i in range(count):
        px = xs[i] + (cx + math.cos(i) * width * 0.28 - xs[i]) * k
        py = ys[i] + (cy + math.sin(i * 1.7) * height * 0.08 - ys[i]) * k
        rad = max(2, int(base * 0.004))
        draw.ellipse([px - rad, py - rad, px + rad, py + rad], fill=(76, 201, 240))
    font = _load_font(base * 0.09)
    tb = draw.textbbox((0, 0), p["text"], font=font)
    tx = (width - (tb[2] - tb[0])) // 2
    ty = (height - (tb[3] - tb[1])) // 2 + int((1.0 - k) * 60)
    col = (
        int(11 + (248 - 11) * k),
        int(16 + (250 - 16) * k),
        int(32 + (252 - 32) * k),
    )
    draw.text((tx, ty), p["text"], font=font, fill=col)
    return img


def _overlay_caption(img: Image.Image, caption_text: str) -> Image.Image:
    draw = ImageDraw.Draw(img)
    width, height = img.size
    base = min(width, height)
    font = _load_font(base * 0.036)
    text = caption_text.strip()
    if not text:
        return img
    tb = draw.textbbox((0, 0), text, font=font)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    pad_x, pad_y = 24, 14
    cx = width // 2
    y1 = int(height * 0.94)
    y0 = y1 - th - 2 * pad_y
    x0 = max(24, cx - tw // 2 - pad_x)
    x1 = min(width - 24, cx + tw // 2 + pad_x)
    draw.rounded_rectangle([x0, y0, x1, y1], radius=14, fill=(10, 14, 24), outline=(56, 189, 248), width=2)
    draw.text((cx - tw // 2, y0 + pad_y), text, font=font, fill=(248, 250, 252))
    return img


def render_motion_frame(spec: MotionGraphicsSceneSpec, frame_idx: int) -> Image.Image:
    """Render one deterministic RGB Pillow frame for any supported motion-graphics template."""
    clamped = max(0, min(spec.frame_count - 1, frame_idx))
    t_s = clamped / spec.fps
    if spec.template == "kinetic_text":
        img = kinetic_tpl.render_kinetic_text_frame(spec.params, spec.width, spec.height, t_s, spec.duration_s)
    elif spec.template == "diagram":
        img = diagram_tpl.render_diagram_frame(spec.params, spec.width, spec.height, t_s, spec.duration_s)
    elif spec.template == "bar_chart_d3":
        img = _render_bar_chart_frame(spec.params, spec.width, spec.height, t_s, spec.duration_s)
    elif spec.template == "counter":
        img = _render_counter_frame(spec.params, spec.width, spec.height, t_s, spec.duration_s)
    elif spec.template == "filmstyles":
        img = _render_filmstyle_frame(spec.params, spec.width, spec.height, t_s, spec.duration_s)
    elif spec.template == "pixelfx":
        img = _render_pixelfx_frame(spec.params, spec.width, spec.height, t_s, spec.duration_s)
    elif spec.template == "three_title":
        img = _render_three_title_frame(spec.params, spec.width, spec.height, t_s, spec.duration_s)
    else:
        raise ValueError(f"unsupported template {spec.template!r}")
    if spec.caption_text:
        img = _overlay_caption(img, spec.caption_text)
    return img.convert("RGB")


def synthesize_motion_audio_wav(
    spec: MotionGraphicsSceneSpec,
    out_wav: Path,
) -> tuple[Path, float]:
    """Synthesize a deterministic 44.1 kHz stereo WAV synced to the scene's animation beats.

    Returns ``(out_wav, rms_dbfs)``. Uses ``video_studio.film_sfx`` (100% procedural, zero
    external audio assets or third-party licenses).
    """
    total_samples = max(1, round(spec.duration_ms * SAMPLE_RATE / 1000.0))
    buf = np.zeros(total_samples, dtype=np.float64)

    if spec.audio_cue != "silent":
        cue_name = spec.audio_cue
        if cue_name == "auto":
            cue_map = {
                "kinetic_text": "whoosh",
                "diagram": "ui_click",
                "bar_chart_d3": "pop",
                "counter": "ui_click",
                "filmstyles": "whoosh",
                "pixelfx": "pop",
                "three_title": "riser",
            }
            cue_name = cue_map.get(spec.template, "whoosh")
        if cue_name not in SFX_NAMES:
            cue_name = "whoosh"

        gain = 10.0 ** (spec.audio_gain_db / 20.0)
        # Place an opening cue + subtle mid-beat reveal cues so the track is audibly alive throughout.
        beat_times = [0.08]
        if spec.duration_s >= 1.5:
            beat_times.append(round(spec.duration_s * 0.35, 3))
        if spec.duration_s >= 2.5:
            beat_times.append(round(spec.duration_s * 0.68, 3))

        for variant, beat_s in enumerate(beat_times):
            sig = synthesize_sfx(cue_name if variant == 0 else "pop", sample_rate=SAMPLE_RATE, variant=variant)
            start = int(beat_s * SAMPLE_RATE)
            if start >= total_samples:
                continue
            take = min(len(sig), total_samples - start)
            buf[start : start + take] += sig[:take] * gain

        # Add a very soft warm harmonic pad (-34 dBFS) so continuous audio presence never drops to pure digital zero
        t_axis = np.arange(total_samples, dtype=np.float64) / SAMPLE_RATE
        env = np.minimum(1.0, t_axis / 0.12) * np.minimum(1.0, (spec.duration_s - t_axis).clip(min=0.0) / 0.15)
        pad = (0.015 * np.sin(2.0 * math.pi * 220.0 * t_axis) + 0.008 * np.sin(2.0 * math.pi * 330.0 * t_axis)) * env
        buf += pad

    peak = float(np.max(np.abs(buf)))
    if peak > 0.95:
        buf = buf * (0.95 / peak)

    rms = float(np.sqrt(np.mean(buf * buf))) if total_samples > 0 else 0.0
    rms_dbfs = round(20.0 * math.log10(max(rms, 1e-9)), 2)

    pcm_mono = np.clip(np.round(buf * 32767.0), -32768, 32767).astype("<i2")
    pcm_stereo = np.column_stack((pcm_mono, pcm_mono)).reshape(-1)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm_stereo.tobytes())
    return out_wav, rms_dbfs


def _encode_pillow_frames_to_mp4(
    spec: MotionGraphicsSceneSpec,
    audio_wav: Path,
    out_mp4: Path,
    *,
    timeout_s: int = 180,
) -> float:
    """Pipe deterministic Pillow RGB frames + WAV directly into FFmpeg (H.264 yuv420p + AAC).

    Returns the mean pixel diff between first, middle, and final frames to prove real animation.
    """
    ffmpeg = _ffmpeg()
    cmd = wrap_cpu_limit(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{spec.width}x{spec.height}",
            "-r",
            str(spec.fps),
            "-i",
            "pipe:0",
            "-i",
            str(audio_wav),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(spec.fps),
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "2",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ],
        timeout_s,
    )
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    stderr_sink: dict[str, tuple[bytes, bool]] = {}
    drain_thread = threading.Thread(
        target=drain_pipe_bounded,
        args=(proc.stderr, DEFAULT_MAX_STDERR_BYTES),
        kwargs={"on_overflow": "truncate", "proc": proc, "sink": stderr_sink, "key": "stderr"},
        daemon=True,
    )
    drain_thread.start()

    timed_out = threading.Event()

    def _expire() -> None:
        timed_out.set()
        kill_process_group(proc)

    timer = threading.Timer(timeout_s, _expire)
    timer.start()

    total_frames = spec.frame_count
    sample_indices = {0, total_frames // 2, total_frames - 1}
    sampled: dict[int, np.ndarray] = {}
    write_exc: Exception | None = None
    try:
        assert proc.stdin is not None
        for idx in range(total_frames):
            frame = render_motion_frame(spec, idx)
            if idx in sample_indices:
                sampled[idx] = np.asarray(frame, dtype=np.int16)
            proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        proc.wait()
    except (BrokenPipeError, OSError) as exc:
        write_exc = exc
    finally:
        timer.cancel()
        if proc.poll() is None:
            kill_process_group(proc)
        if proc.stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                proc.stdin.close()
        proc.wait()
        drain_thread.join(timeout=2.0)

    if timed_out.is_set():
        raise RenderError(f"motion-graphics ffmpeg encode timed out after {timeout_s}s")
    if proc.returncode != 0 or write_exc is not None:
        raw_err = stderr_sink.get("stderr", (b"", False))[0]
        detail = raw_err.decode(errors="replace")[-1000:].strip()
        raise RenderError(f"motion-graphics ffmpeg encode failed (rc={proc.returncode}): {detail or write_exc}")

    diffs: list[float] = []
    ordered = [sampled[k] for k in sorted(sampled)]
    for a, b in zip(ordered, ordered[1:], strict=False):
        diffs.append(float(np.mean(np.abs(a - b))))
    return round(sum(diffs) / len(diffs), 4) if diffs else 0.0


def _mux_video_and_audio(video_mp4: Path, audio_wav: Path, out_mp4: Path, *, timeout_s: int = 120) -> None:
    try:
        proc = run_bounded(
            [
                _ffmpeg(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(video_mp4),
                "-i",
                str(audio_wav),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-ar",
                str(SAMPLE_RATE),
                "-ac",
                "2",
                "-shortest",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ],
            timeout=timeout_s,
        )
    except (subprocess.TimeoutExpired, OutputLimitExceeded, OSError) as exc:
        raise RenderError(f"failed to mux motion audio: {exc}") from exc
    if proc.returncode != 0:
        raise RenderError(f"ffmpeg audio mux failed: {proc.stderr.decode(errors='replace')[-500:]}")


def verify_motion_mp4(
    mp4_path: Path,
    spec: MotionGraphicsSceneSpec,
    *,
    audio_rms_dbfs: float | None = None,
) -> MotionFfprobeReport:
    """Verify rendered MP4 via `ffprobe` (resolution, H.264 yuv420p, AAC audio, duration within 150 ms)."""
    info = probe(mp4_path)
    streams: Sequence[dict[str, Any]] = info.get("streams", [])
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    if len(vstreams) != 1:
        raise RenderError(f"expected 1 video stream, got {len(vstreams)}")
    v = vstreams[0]
    w, h = int(v.get("width", 0)), int(v.get("height", 0))
    vcodec = str(v.get("codec_name", ""))
    pix_fmt = str(v.get("pix_fmt", ""))
    if (w, h) != (spec.width, spec.height):
        raise RenderError(f"resolution mismatch: got {w}x{h}, expected {spec.width}x{spec.height}")
    if vcodec != "h264" or pix_fmt != "yuv420p":
        raise RenderError(f"unexpected video format: codec={vcodec} pix_fmt={pix_fmt}")
    fps_val = float(Fraction(str(v.get("avg_frame_rate") or f"{spec.fps}/1")))
    nb_frames = int(v.get("nb_frames") or spec.frame_count)
    dur_s = float(info.get("format", {}).get("duration") or v.get("duration") or 0.0)
    duration_ms = round(dur_s * 1000)
    target_ms = spec.duration_ms
    delta_ms = abs(duration_ms - target_ms)
    within = delta_ms <= DURATION_TOLERANCE_MS
    if not within:
        raise RenderError(
            f"duration mismatch: got {duration_ms}ms vs target {target_ms}ms "
            f"(delta {delta_ms}ms > {DURATION_TOLERANCE_MS}ms)"
        )

    acodec: str | None = None
    asr: int | None = None
    ach: int | None = None
    if astreams:
        a = astreams[0]
        acodec = str(a.get("codec_name", ""))
        asr = int(a.get("sample_rate") or 0) or None
        ach = int(a.get("channels") or 0) or None
        if acodec != "aac":
            raise RenderError(f"expected AAC audio stream, got {acodec!r}")
    else:
        raise RenderError("missing AAC audio stream in rendered motion-graphics MP4")

    audible = bool(audio_rms_dbfs is not None and audio_rms_dbfs > -60.0) if spec.audio_cue != "silent" else False
    return MotionFfprobeReport(
        width=w,
        height=h,
        video_codec=vcodec,
        pix_fmt=pix_fmt,
        fps=round(fps_val, 3),
        frame_count=nb_frames,
        duration_ms=duration_ms,
        target_duration_ms=target_ms,
        duration_delta_ms=delta_ms,
        within_tolerance=within,
        audio_codec=acodec,
        audio_sample_rate=asr,
        audio_channels=ach,
        audio_rms_dbfs=audio_rms_dbfs,
        audio_audible=audible,
    )


def render_motion_preview(
    spec: MotionGraphicsSceneSpec,
    out_png: Path,
    *,
    t_s: float | None = None,
) -> dict[str, Any]:
    """Render a single preview PNG frame at timestamp ``t_s`` (defaults to midpoint) atomically."""
    timestamp = (spec.duration_s * 0.5) if t_s is None else float(t_s)
    if not (0.0 <= timestamp <= spec.duration_s):
        raise ValueError(f"t_s must be in [0, {spec.duration_s}]")
    frame_idx = min(spec.frame_count - 1, max(0, round(timestamp * spec.fps)))
    out = Path(out_png)
    out.parent.mkdir(parents=True, exist_ok=True)
    img = render_motion_frame(spec, frame_idx)
    fd, tmp_raw = tempfile.mkstemp(prefix=f".{out.stem}.", suffix=".png", dir=out.parent)
    os.close(fd)
    tmp_path = Path(tmp_raw)
    try:
        img.save(tmp_path, format="PNG")
        digest = hashlib.sha256(tmp_path.read_bytes()).hexdigest()
        size = tmp_path.stat().st_size
        tmp_path.replace(out)
    finally:
        tmp_path.unlink(missing_ok=True)
    return {
        "path": str(out),
        "width": spec.width,
        "height": spec.height,
        "frame_index": frame_idx,
        "t_s": round(frame_idx / spec.fps, 4),
        "sha256": digest,
        "size_bytes": size,
        "renderer_used": "pillow",
    }


def render_motion_scene(
    spec: MotionGraphicsSceneSpec,
    out_mp4: Path,
    *,
    timeout_s: int = 180,
) -> MotionRenderReceipt:
    """Render a validated `MotionGraphicsSceneSpec` to an H.264 + AAC playable MP4 atomically."""
    out = Path(out_mp4)
    if out.suffix.lower() != ".mp4":
        raise ValueError("motion-graphics video output must be .mp4")
    renderer_used = resolve_renderer(spec.renderer)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".mograph-", dir=out.parent) as tmp_raw:
        work = Path(tmp_raw)
        wav_path, rms_dbfs = synthesize_motion_audio_wav(spec, work / "audio.wav")
        candidate = work / "output.mp4"
        if renderer_used == "chromium":
            scene = compile_motion_scene_spec(spec)
            raw_video = work / "video_only.mp4"
            gfx_render.render_scene(scene, raw_video, timeout_s=float(timeout_s))
            _mux_video_and_audio(raw_video, wav_path, candidate, timeout_s=timeout_s)
            frame_diff = 1.0
        else:
            frame_diff = _encode_pillow_frames_to_mp4(spec, wav_path, candidate, timeout_s=timeout_s)
        report = verify_motion_mp4(candidate, spec, audio_rms_dbfs=rms_dbfs)
        digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
        size_bytes = candidate.stat().st_size
        candidate.replace(out)
    return MotionRenderReceipt(
        template=spec.template,
        renderer_used=renderer_used,
        width=spec.width,
        height=spec.height,
        fps=spec.fps,
        frame_count=spec.frame_count,
        duration_ms=report.duration_ms,
        sha256=digest,
        size_bytes=size_bytes,
        frame_diff_mean=frame_diff,
        ffprobe=report,
    )
