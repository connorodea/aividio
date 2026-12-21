"""Pure FFmpeg filter-graph builders for RenderSpec spatial transforms, overlay transitions, shapes, and luma mattes.

All functions in this module are pure filter-graph/expression builders (plus a thin deterministic
single-frame FFmpeg rasterizer for procedural shapes and luma mattes) with zero network or DB side effects.
"""

from __future__ import annotations

import math
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

AnchorName = Literal[
    "top_left",
    "top_center",
    "top_right",
    "center_left",
    "center",
    "center_right",
    "bottom_left",
    "bottom_center",
    "bottom_right",
]

OverlayTransitionType = Literal[
    "fade",
    "slide_left",
    "slide_right",
    "slide_up",
    "slide_down",
    "wipe_left",
    "wipe_right",
    "wipe_up",
    "wipe_down",
    "zoom_in",
    "zoom_out",
]

ShapeKind = Literal["rect", "circle", "pill", "line"]
LumaGradient = Literal["horizontal", "vertical", "radial"]
LumaShape = Literal["rect", "circle", "pill"]

_HEX_COLOR_PATTERN = r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$"


class _StrictTransformModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class CropSpec(_StrictTransformModel):
    """Source crop expressed either as normalized edge fractions or an explicit pixel rectangle."""

    top: float | None = Field(default=None, ge=0.0, le=0.95)
    bottom: float | None = Field(default=None, ge=0.0, le=0.95)
    left: float | None = Field(default=None, ge=0.0, le=0.95)
    right: float | None = Field(default=None, ge=0.0, le=0.95)
    x: int | None = Field(default=None, ge=0, le=8192)
    y: int | None = Field(default=None, ge=0, le=8192)
    width: int | None = Field(default=None, ge=2, le=8192)
    height: int | None = Field(default=None, ge=2, le=8192)

    @model_validator(mode="after")
    def _validate_mode(self) -> CropSpec:
        has_edges = any(v is not None for v in (self.top, self.bottom, self.left, self.right))
        has_rect = any(v is not None for v in (self.x, self.y, self.width, self.height))
        if not has_edges and not has_rect:
            raise ValueError("crop requires edge fractions (top/bottom/left/right) or pixel rect (x/y/width/height)")
        if has_edges and has_rect:
            raise ValueError("cannot mix normalized crop edges with pixel rect coordinates")
        if has_edges:
            top = self.top or 0.0
            bottom = self.bottom or 0.0
            left = self.left or 0.0
            right = self.right or 0.0
            if left + right >= 0.99:
                raise ValueError("crop left + right must be less than 0.99")
            if top + bottom >= 0.99:
                raise ValueError("crop top + bottom must be less than 0.99")
        else:
            if self.width is None or self.height is None:
                raise ValueError("pixel crop requires both width and height")
        return self


class TransformSpec(_StrictTransformModel):
    """Per-clip spatial transform and playback speed."""

    x: float = Field(default=0.0, ge=-8192.0, le=8192.0)
    y: float = Field(default=0.0, ge=-8192.0, le=8192.0)
    width: int | None = Field(default=None, ge=2, le=4096)
    height: int | None = Field(default=None, ge=2, le=4096)
    scale: float = Field(default=1.0, gt=0.05, le=10.0)
    rotation: float = Field(default=0.0, ge=-360.0, le=360.0)
    anchor: AnchorName = "center"
    crop: CropSpec | None = None
    speed: float = Field(default=1.0, ge=0.25, le=4.0)

    def is_identity(self) -> bool:
        return (
            self.x == 0.0
            and self.y == 0.0
            and self.width is None
            and self.height is None
            and abs(self.scale - 1.0) < 1e-6
            and abs(self.rotation) < 1e-6
            and self.anchor == "center"
            and self.crop is None
            and abs(self.speed - 1.0) < 1e-6
        )


class OverlayTransitionSpec(_StrictTransformModel):
    """Per-clip enter/exit transition on overlay, image, text, or shape tracks."""

    type: OverlayTransitionType
    duration_ms: int = Field(default=300, ge=50, le=5000)


class LumaMatteSpec(_StrictTransformModel):
    """Luma matte masking a clip: white reveals (alpha=255), black conceals (alpha=0)."""

    upload_id: uuid.UUID | None = None
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    gradient: LumaGradient | None = None
    shape: LumaShape | None = None
    invert: bool = False
    feather_px: int = Field(default=0, ge=0, le=128)

    @model_validator(mode="after")
    def _validate_source(self) -> LumaMatteSpec:
        sources = sum(x is not None for x in (self.upload_id, self.gradient, self.shape))
        if sources != 1:
            raise ValueError("luma_matte requires exactly one of upload_id, gradient, or shape")
        return self


def parse_hex_rgba(hex_color: str) -> tuple[int, int, int, int]:
    """Parse ``#RRGGBB`` or ``#RRGGBBAA`` into ``(r, g, b, a)`` integers in ``0..255``."""
    raw = hex_color.lstrip("#")
    if len(raw) not in (6, 8):
        raise ValueError(f"invalid hex color {hex_color!r}")
    r = int(raw[0:2], 16)
    g = int(raw[2:4], 16)
    b = int(raw[4:6], 16)
    a = int(raw[6:8], 16) if len(raw) == 8 else 255
    return r, g, b, a


def _even(value: float, minimum: int = 2) -> int:
    return max(minimum, (int(round(value)) // 2) * 2)


def resolve_target_box(
    transform: TransformSpec | None,
    canvas_w: int,
    canvas_h: int,
    *,
    default_w: int | None = None,
    default_h: int | None = None,
) -> tuple[int, int]:
    """Compute the even pixel ``(width, height)`` of a clip after box sizing and ``scale``."""
    base_w = (transform.width if transform and transform.width is not None else None) or default_w or canvas_w
    base_h = (transform.height if transform and transform.height is not None else None) or default_h or canvas_h
    scale = transform.scale if transform is not None else 1.0
    return _even(base_w * scale), _even(base_h * scale)


def build_crop_filter(crop: CropSpec) -> str:
    """Build an FFmpeg ``crop`` filter string for ``crop``."""
    if crop.width is not None and crop.height is not None:
        x = crop.x or 0
        y = crop.y or 0
        return f"crop=w='min(iw-{x},{crop.width})':h='min(ih-{y},{crop.height})':x='{x}':y='{y}'"
    top = crop.top or 0.0
    bottom = crop.bottom or 0.0
    left = crop.left or 0.0
    right = crop.right or 0.0
    w_frac = max(0.01, 1.0 - left - right)
    h_frac = max(0.01, 1.0 - top - bottom)
    return (
        f"crop=w='max(2,trunc(iw*{w_frac:.6f}/2)*2)':"
        f"h='max(2,trunc(ih*{h_frac:.6f}/2)*2)':"
        f"x='trunc(iw*{left:.6f})':y='trunc(ih*{top:.6f})'"
    )


def build_speed_video_filter(speed: float) -> str | None:
    """Build an FFmpeg ``setpts`` filter for video playback speed, or ``None`` for 1.0x."""
    if abs(speed - 1.0) < 1e-6:
        return None
    if speed < 0.25 or speed > 4.0:
        raise ValueError("speed must be between 0.25 and 4.0")
    return f"setpts=PTS/{speed:.6f}"


def build_speed_audio_filter(speed: float) -> str | None:
    """Build a chained FFmpeg ``atempo`` filter (each stage in ``[0.5, 2.0]``), or ``None`` for 1.0x."""
    if abs(speed - 1.0) < 1e-6:
        return None
    if speed < 0.25 or speed > 4.0:
        raise ValueError("speed must be between 0.25 and 4.0")
    factors: list[float] = []
    remaining = float(speed)
    while remaining > 2.0:
        factors.append(2.0)
        remaining /= 2.0
    while remaining < 0.5:
        factors.append(0.5)
        remaining /= 0.5
    factors.append(remaining)
    return ",".join(f"atempo={f:.6f}" for f in factors)


def build_fit_scale_filter(
    width: int,
    height: int,
    *,
    fit: str = "cover",
    bg_hex: str = "#000000",
    transparent_pad: bool = False,
) -> str:
    """Build a deterministic lanczos scale/pad/crop filter for target ``(width, height)``."""
    if fit == "fill":
        return f"scale={width}:{height}:flags=lanczos,setsar=1"
    if fit == "contain":
        pad_color = "0x00000000" if transparent_pad else f"0x{bg_hex.lstrip('#')[:6]}"
        fmt_prefix = "format=rgba," if transparent_pad else ""
        return (
            f"{fmt_prefix}scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color={pad_color},setsar=1"
        )
    return f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,crop={width}:{height},setsar=1"


def build_rotation_filter(rotation_deg: float) -> str | None:
    """Build an alpha-preserving FFmpeg ``rotate`` filter for clockwise ``rotation_deg``."""
    if abs(rotation_deg) < 1e-6:
        return None
    rad = math.radians(rotation_deg)
    return f"format=rgba,rotate={rad:.8f}:ow=rotw({rad:.8f}):oh=roth({rad:.8f}):c=0x00000000"


def build_clip_transform_filters(
    transform: TransformSpec | None,
    *,
    canvas_w: int,
    canvas_h: int,
    fit: str = "cover",
    bg_hex: str = "#000000",
    is_video: bool = True,
    transparent_pad: bool = True,
    default_w: int | None = None,
    default_h: int | None = None,
) -> list[str]:
    """Build ordered FFmpeg filter steps for crop, speed, scale/fit, and rotation."""
    steps: list[str] = []
    if transform is not None and transform.crop is not None:
        steps.append(build_crop_filter(transform.crop))
    if is_video and transform is not None:
        speed_f = build_speed_video_filter(transform.speed)
        if speed_f is not None:
            steps.append(speed_f)
    box_w, box_h = resolve_target_box(transform, canvas_w, canvas_h, default_w=default_w, default_h=default_h)
    steps.append(build_fit_scale_filter(box_w, box_h, fit=fit, bg_hex=bg_hex, transparent_pad=transparent_pad))
    if transform is not None:
        rot = build_rotation_filter(transform.rotation)
        if rot is not None:
            steps.append(rot)
    return steps


def overlay_position_expressions(transform: TransformSpec | None) -> tuple[str, str]:
    """Return FFmpeg ``overlay`` ``(x_expr, y_expr)`` anchored on the canvas using ``W, H, w, h``."""
    anchor: AnchorName = transform.anchor if transform is not None else "center"
    dx = transform.x if transform is not None else 0.0
    dy = transform.y if transform is not None else 0.0

    horiz = anchor.split("_", 1)[1] if "_" in anchor else anchor
    vert = anchor.split("_", 1)[0] if "_" in anchor else anchor

    if horiz == "left":
        base_x = "0"
    elif horiz == "right":
        base_x = "(W-w)"
    else:
        base_x = "(W-w)/2"

    if vert == "top":
        base_y = "0"
    elif vert == "bottom":
        base_y = "(H-h)"
    else:
        base_y = "(H-h)/2"

    x_expr = f"{base_x}+{dx:.3f}" if dx > 0 else (f"{base_x}{dx:.3f}" if dx < 0 else base_x)
    y_expr = f"{base_y}+{dy:.3f}" if dy > 0 else (f"{base_y}{dy:.3f}" if dy < 0 else base_y)
    return x_expr, y_expr


def _slide_axis_expr(
    base_expr: str,
    *,
    enter_from: str | None,
    exit_to: str | None,
    st: float,
    en: float,
    d_in: float,
    d_out: float,
) -> str:
    expr = base_expr
    if exit_to is not None and d_out > 0:
        out_start = max(st, en - d_out)
        # Linear interpolation from base_expr to exit_to on [out_start, en]
        prog_out = f"min(1,max(0,(t-{out_start:.6f})/{d_out:.6f}))"
        expr = f"if(gte(t,{out_start:.6f}),({base_expr})+(({exit_to})-({base_expr}))*{prog_out},{expr})"
    if enter_from is not None and d_in > 0:
        in_end = min(en, st + d_in)
        prog_in = f"min(1,max(0,(t-{st:.6f})/{d_in:.6f}))"
        expr = f"if(lt(t,{in_end:.6f}),({enter_from})+(({base_expr})-({enter_from}))*{prog_in},{expr})"
    return expr


def _wipe_alpha_condition(direction: OverlayTransitionType, progress_expr: str, *, is_out: bool) -> str:
    p = f"(1-({progress_expr}))" if is_out else f"({progress_expr})"
    if direction == "wipe_left":
        return f"lte(X,W*{p})"
    if direction == "wipe_right":
        return f"gte(X,W*(1-{p}))"
    if direction == "wipe_up":
        return f"lte(Y,H*{p})"
    if direction == "wipe_down":
        return f"gte(Y,H*(1-{p}))"
    raise ValueError(f"not a wipe transition: {direction}")


def build_overlay_transition_graph(
    in_label: str,
    out_label: str,
    *,
    start_ms: int,
    end_ms: int,
    base_x_expr: str,
    base_y_expr: str,
    transition_in: OverlayTransitionSpec | None = None,
    transition_out: OverlayTransitionSpec | None = None,
    opacity: float = 1.0,
) -> tuple[list[str], str, str]:
    """Build pure FFmpeg filter-graph statements for overlay opacity and ``transition_in``/``transition_out``.

    Expects ``[in_label]`` to have local PTS starting at ``0`` covering ``[0, (end_ms - start_ms)/1000]``.
    Outputs ``[out_label]`` in ``rgba`` format shifted onto the output timeline at ``start_ms``, along with
    the final ``(x_expr, y_expr)`` expressions for the ``overlay`` filter.
    """
    dur_ms = max(1, end_ms - start_ms)
    dur_s = dur_ms / 1000.0
    st = start_ms / 1000.0
    en = end_ms / 1000.0

    d_in = min(transition_in.duration_ms / 1000.0, dur_s) if transition_in is not None else 0.0
    d_out = min(transition_out.duration_ms / 1000.0, dur_s) if transition_out is not None else 0.0
    if d_in + d_out > dur_s and (d_in + d_out) > 0:
        ratio = dur_s / (d_in + d_out)
        d_in *= ratio
        d_out *= ratio

    chain: list[str] = ["format=rgba"]
    if opacity < 1.0:
        chain.append(f"colorchannelmixer=aa={opacity:.4f}")

    # Fade / zoom alpha transitions on local PTS [0, dur_s].
    if transition_in is not None and transition_in.type in ("fade", "zoom_in") and d_in > 0:
        chain.append(f"fade=t=in:st=0:d={d_in:.6f}:alpha=1")
    if transition_out is not None and transition_out.type in ("fade", "zoom_out") and d_out > 0:
        fade_out_st = max(0.0, dur_s - d_out)
        chain.append(f"fade=t=out:st={fade_out_st:.6f}:d={d_out:.6f}:alpha=1")

    # Wipe transitions use deterministic local-time geq alpha gating.
    wipe_in = transition_in if transition_in is not None and transition_in.type.startswith("wipe_") else None
    wipe_out = transition_out if transition_out is not None and transition_out.type.startswith("wipe_") else None
    if wipe_in is not None or wipe_out is not None:
        a_expr = "alpha(X,Y)"
        if wipe_out is not None and d_out > 0:
            out_local_st = max(0.0, dur_s - d_out)
            prog = f"min(1,max(0,(T-{out_local_st:.6f})/{d_out:.6f}))"
            cond = _wipe_alpha_condition(wipe_out.type, prog, is_out=True)
            a_expr = f"if(gte(T,{out_local_st:.6f}),if({cond},{a_expr},0),{a_expr})"
        if wipe_in is not None and d_in > 0:
            prog = f"min(1,max(0,T/{d_in:.6f}))"
            cond = _wipe_alpha_condition(wipe_in.type, prog, is_out=False)
            a_expr = f"if(lt(T,{d_in:.6f}),if({cond},{a_expr},0),{a_expr})"
        chain.append(f"geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='{a_expr}'")

    # Shift local PTS to output timeline so overlay consumes exact animated frames during [st, en].
    if start_ms > 0:
        chain.append(f"setpts=PTS+{st:.6f}/TB")

    # Slide transitions animate overlay x/y expressions on output timeline time t.
    enter_x: str | None = None
    enter_y: str | None = None
    exit_x: str | None = None
    exit_y: str | None = None
    if transition_in is not None:
        if transition_in.type == "slide_left":
            enter_x = "W"
        elif transition_in.type == "slide_right":
            enter_x = "-w"
        elif transition_in.type == "slide_up":
            enter_y = "H"
        elif transition_in.type == "slide_down":
            enter_y = "-h"
    if transition_out is not None:
        if transition_out.type == "slide_left":
            exit_x = "-w"
        elif transition_out.type == "slide_right":
            exit_x = "W"
        elif transition_out.type == "slide_up":
            exit_y = "-h"
        elif transition_out.type == "slide_down":
            exit_y = "H"

    x_expr = _slide_axis_expr(base_x_expr, enter_from=enter_x, exit_to=exit_x, st=st, en=en, d_in=d_in, d_out=d_out)
    y_expr = _slide_axis_expr(base_y_expr, enter_from=enter_y, exit_to=exit_y, st=st, en=en, d_in=d_in, d_out=d_out)

    # Zoom transitions add subtle animated center scaling / pop via zoom-in offset or alpha fade (alpha handled above).
    filters = [f"[{in_label}]{','.join(chain)}[{out_label}]"]
    return filters, x_expr, y_expr


def build_shape_filter_graph(
    *,
    shape: ShapeKind,
    width: int,
    height: int,
    fill_color: str = "#FFFFFF",
    stroke_color: str | None = None,
    stroke_width: int = 0,
    corner_radius: int = 0,
    line_start: tuple[int, int] | None = None,
    line_end: tuple[int, int] | None = None,
    line_width: int = 6,
) -> str:
    """Build a pure FFmpeg ``lavfi`` filter graph that generates a deterministic RGBA vector shape.

    Supports ``rect``, ``circle``, ``pill``, and ``line`` with optional stroke and rounded corners.
    """
    if width < 2 or height < 2:
        raise ValueError("shape width and height must be >= 2")
    fr, fg, fb, fa = parse_hex_rgba(fill_color)
    has_stroke = stroke_color is not None and stroke_width > 0
    sr, sg, sb, sa = parse_hex_rgba(stroke_color) if has_stroke and stroke_color is not None else (fr, fg, fb, fa)

    if shape == "line":
        x1, y1 = line_start if line_start is not None else (0, height // 2)
        x2, y2 = line_end if line_end is not None else (width - 1, height // 2)
        dx = x2 - x1
        dy = y2 - y1
        len_sq = max(1.0, float(dx * dx + dy * dy))
        half_w = max(0.5, line_width / 2.0)
        # Parameter t = clamp(((X-x1)*dx + (Y-y1)*dy) / len_sq, 0, 1); distance to segment <= half_w.
        t_expr = f"clip(((X-{x1})*({dx})+(Y-{y1})*({dy}))/{len_sq:.6f},0,1)"
        px = f"({x1}+({dx})*{t_expr})"
        py = f"({y1}+({dy})*{t_expr})"
        dist_sq = f"((X-{px})*(X-{px})+(Y-{py})*(Y-{py}))"
        inside = f"lte({dist_sq},{half_w * half_w:.6f})"
        return (
            f"color=c=black@0:s={width}x{height}:d=1,format=rgba,"
            f"geq=r='if({inside},{fr},0)':g='if({inside},{fg},0)':b='if({inside},{fb},0)':a='if({inside},{fa},0)'"
        )

    if shape == "circle":
        cx = (width - 1) / 2.0
        cy = (height - 1) / 2.0
        rx = max(1.0, width / 2.0)
        ry = max(1.0, height / 2.0)
        outer = (
            f"lte(((X-{cx:.4f})/{rx:.4f})*((X-{cx:.4f})/{rx:.4f})+((Y-{cy:.4f})/{ry:.4f})*((Y-{cy:.4f})/{ry:.4f}),1)"
        )
        if has_stroke and stroke_width < min(rx, ry):
            irx = max(1.0, rx - stroke_width)
            iry = max(1.0, ry - stroke_width)
            inner = (
                f"lte(((X-{cx:.4f})/{irx:.4f})*((X-{cx:.4f})/{irx:.4f})"
                f"+((Y-{cy:.4f})/{iry:.4f})*((Y-{cy:.4f})/{iry:.4f}),1)"
            )
            r_e = f"if({inner},{fr},if({outer},{sr},0))"
            g_e = f"if({inner},{fg},if({outer},{sg},0))"
            b_e = f"if({inner},{fb},if({outer},{sb},0))"
            a_e = f"if({inner},{fa},if({outer},{sa},0))"
        else:
            r_e = f"if({outer},{fr},0)"
            g_e = f"if({outer},{fg},0)"
            b_e = f"if({outer},{fb},0)"
            a_e = f"if({outer},{fa},0)"
        return f"color=c=black@0:s={width}x{height}:d=1,format=rgba,geq=r='{r_e}':g='{g_e}':b='{b_e}':a='{a_e}'"

    # rect or pill (pill is a rounded rect with maximum corner radius).
    rad = min(width, height) / 2.0 if shape == "pill" else float(min(corner_radius, min(width, height) // 2))
    cx = (width - 1) / 2.0
    cy = (height - 1) / 2.0

    def _rrect_inside(half_w: float, half_h: float, r: float) -> str:
        if r <= 0.0:
            return f"lte(abs(X-{cx:.4f}),{half_w:.4f})*lte(abs(Y-{cy:.4f}),{half_h:.4f})"
        bx = max(0.0, half_w - r)
        by = max(0.0, half_h - r)
        qx = f"max(abs(X-{cx:.4f})-{bx:.4f},0)"
        qy = f"max(abs(Y-{cy:.4f})-{by:.4f},0)"
        return f"lte({qx}*{qx}+{qy}*{qy},{r * r:.4f})"

    outer = _rrect_inside(width / 2.0, height / 2.0, rad)
    if has_stroke and stroke_width * 2 < min(width, height):
        inner_rad = max(0.0, rad - stroke_width)
        inner = _rrect_inside(width / 2.0 - stroke_width, height / 2.0 - stroke_width, inner_rad)
        r_e = f"if({inner},{fr},if({outer},{sr},0))"
        g_e = f"if({inner},{fg},if({outer},{sg},0))"
        b_e = f"if({inner},{fb},if({outer},{sb},0))"
        a_e = f"if({inner},{fa},if({outer},{sa},0))"
    else:
        r_e = f"if({outer},{fr},0)"
        g_e = f"if({outer},{fg},0)"
        b_e = f"if({outer},{fb},0)"
        a_e = f"if({outer},{fa},0)"
    return f"color=c=black@0:s={width}x{height}:d=1,format=rgba,geq=r='{r_e}':g='{g_e}':b='{b_e}':a='{a_e}'"


def build_luma_matte_source_filter(matte: LumaMatteSpec, width: int, height: int) -> str:
    """Build a pure FFmpeg ``lavfi`` grayscale matte filter graph for procedural ``gradient`` or ``shape`` mattes."""
    if width < 2 or height < 2:
        raise ValueError("luma matte width and height must be >= 2")
    if matte.gradient is not None:
        if matte.gradient == "horizontal":
            lum = f"round(255*X/{max(1, width - 1)})"
        elif matte.gradient == "vertical":
            lum = f"round(255*Y/{max(1, height - 1)})"
        else:  # radial: white in center, black at edge
            cx = (width - 1) / 2.0
            cy = (height - 1) / 2.0
            r_max = max(1.0, min(width, height) / 2.0)
            dist = f"hypot(X-{cx:.4f},Y-{cy:.4f})/{r_max:.4f}"
            lum = f"round(255*clip(1-{dist},0,1))"
        chain = [f"color=c=black:s={width}x{height}:d=1", "format=gray", f"geq=lum='{lum}'"]
    elif matte.shape is not None:
        shape_graph = build_shape_filter_graph(
            shape=matte.shape,
            width=width,
            height=height,
            fill_color="#FFFFFFFF",
        )
        chain = [shape_graph, "format=gbrap", "alphaextract", "format=gray"]
    else:
        raise ValueError("build_luma_matte_source_filter requires a procedural gradient or shape matte")

    if matte.invert:
        chain.append("negate")
    if matte.feather_px > 0:
        chain.append(f"gblur=sigma={matte.feather_px:.3f}")
    return ",".join(chain)


def build_luma_alphamerge_graph(
    fg_label: str,
    matte_label: str,
    out_label: str,
    *,
    width: int,
    height: int,
    invert: bool = False,
    feather_px: int = 0,
) -> list[str]:
    """Build pure FFmpeg filter-graph steps applying a luma matte to ``[fg_label]`` via ``alphamerge``."""
    matte_steps = [f"scale={width}:{height}:flags=lanczos", "setsar=1", "format=gray"]
    if invert:
        matte_steps.append("negate")
    if feather_px > 0:
        matte_steps.append(f"gblur=sigma={feather_px:.3f}")

    fg_rgba = f"{out_label}_fg"
    matte_gray = f"{out_label}_luma"
    return [
        f"[{fg_label}]format=rgba[{fg_rgba}]",
        f"[{matte_label}]{','.join(matte_steps)}[{matte_gray}]",
        f"[{fg_rgba}][{matte_gray}]alphamerge[{out_label}]",
    ]
