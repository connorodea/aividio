"""Pure FFmpeg filter-graph builders for per-clip and per-track RenderSpec visual filters and LUTs.

Supports: ``grayscale``, ``sepia``, ``blur``, ``contrast``, ``boost``, ``darken``, ``lighten``, ``vignette``, and
``lut`` (via ``lut_id`` resolved safely from the verified effects pack manifest or an explicit allowlisted LUT map).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from video_studio.effects import filter_path, load_library

FilterName = Literal[
    "grayscale",
    "sepia",
    "blur",
    "contrast",
    "boost",
    "darken",
    "lighten",
    "vignette",
    "cinematic",
    "vintage",
    "dark_moody",
    "film_grain",
    "letterbox",
    "lut",
]

_SAFE_LUT_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"


class _StrictFilterModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ClipFilterSpec(_StrictFilterModel):
    """One declarative visual filter applied to a clip or track."""

    name: FilterName = "lut"
    strength: float = Field(default=1.0, ge=0.0, le=1.0)
    radius: float | None = Field(default=None, gt=0.0, le=50.0, description="Blur sigma radius (for name='blur')")
    value: float | None = Field(
        default=None, ge=0.1, le=3.0, description="Contrast multiplier (for name='contrast', default 1.25)"
    )
    brightness: float = Field(
        default=0.0, ge=-1.0, le=1.0, description="Optional brightness offset for name='contrast'"
    )
    saturation: float = Field(default=1.0, ge=0.0, le=3.0, description="Optional saturation scale for name='contrast'")
    aspect_ratio: float | None = Field(
        default=None,
        gt=1.0,
        le=4.0,
        description="Target display aspect ratio for name='letterbox' (e.g. 2.35 for 2.35:1)",
    )
    lut_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=_SAFE_LUT_ID_PATTERN,
        description="Verified LUT asset identifier from the effects pack (required when name='lut')",
    )

    @model_validator(mode="before")
    @classmethod
    def _infer_lut_name(cls, data: object) -> object:
        if isinstance(data, Mapping) and "name" not in data and "lut_id" in data:
            return {**data, "name": "lut"}
        return data

    @model_validator(mode="after")
    def _validate_filter_fields(self) -> ClipFilterSpec:
        if self.name == "lut":
            if not self.lut_id:
                raise ValueError("lut filter requires lut_id")
        else:
            if self.lut_id is not None:
                raise ValueError("lut_id is only allowed when name='lut'")
        return self


def resolve_lut_path(
    lut_id: str,
    *,
    effects_dir: Path | None = None,
    local_luts: Mapping[str, Path] | None = None,
) -> Path:
    """Resolve ``lut_id`` safely to a readable ``.cube``/LUT file without allowing path traversal."""
    if not lut_id or "/" in lut_id or "\\" in lut_id or ".." in lut_id:
        raise ValueError(f"invalid lut_id {lut_id!r}")
    if local_luts is not None and lut_id in local_luts:
        candidate = Path(local_luts[lut_id])
        if not candidate.is_file() or candidate.is_symlink():
            raise ValueError(f"LUT file for {lut_id!r} is missing or invalid")
        return candidate
    library = load_library(effects_dir)
    if library is None:
        raise ValueError(f"LUT {lut_id!r} unavailable: effects pack is not configured")
    asset = library.usable(lut_id, "lut")
    if asset is None:
        raise ValueError(f"LUT {lut_id!r} is not present or failed checksum verification in effects pack")
    return library.root / asset.path


def _sepia_filter(strength: float) -> str:
    s = max(0.0, min(1.0, float(strength)))
    inv = 1.0 - s
    rr = inv + 0.393 * s
    rg = 0.769 * s
    rb = 0.189 * s
    gr = 0.349 * s
    gg = inv + 0.686 * s
    gb = 0.168 * s
    br = 0.272 * s
    bg = 0.534 * s
    bb = inv + 0.131 * s
    return f"colorchannelmixer={rr:.4f}:{rg:.4f}:{rb:.4f}:0:{gr:.4f}:{gg:.4f}:{gb:.4f}:0:{br:.4f}:{bg:.4f}:{bb:.4f}:0"


def letterbox_filter_expr(ratio: float) -> str:
    """Build an aspect-aware FFmpeg drawbox letterbox filter that skips sub-pixel bars safely.

    FFmpeg's ``drawbox`` interprets ``h=0`` as full frame height (painting the entire frame black).
    We compute one integer bar height ``floor((ih - iw/ratio)/2)`` and only activate the boxes when
    that integer bar height is at least 1 pixel; otherwise the boxes are placed off-screen.
    """
    r = float(ratio)
    bar = f"floor((ih-iw/{r:.6f})/2)"
    active = f"gte({bar}\\,1)"
    return (
        f"drawbox=x=0:y=if({active}\\,0\\,ih+1):w=iw:h=if({active}\\,{bar}\\,1):color=black:t=fill,"
        f"drawbox=x=0:y=if({active}\\,ih-{bar}\\,ih+1):w=iw:h=if({active}\\,{bar}\\,1):color=black:t=fill"
    )


def _lerp(neutral: float, target: float, strength: float) -> float:
    return neutral + (target - neutral) * strength


def build_single_filter_expr(
    spec: ClipFilterSpec,
    *,
    effects_dir: Path | None = None,
    local_luts: Mapping[str, Path] | None = None,
) -> str:
    """Build a single FFmpeg linear filter expression for ``spec`` (when full-strength or non-blended)."""
    name = spec.name
    strength = spec.strength

    if name == "grayscale":
        sat = max(0.0, 1.0 - strength)
        return f"hue=s={sat:.4f}"
    if name == "sepia":
        return _sepia_filter(strength)
    if name == "blur":
        sigma = spec.radius if spec.radius is not None else max(0.5, 6.0 * strength)
        return f"gblur=sigma={sigma:.3f}"
    if name == "contrast":
        val = spec.value if spec.value is not None else 1.25
        return f"eq=contrast={val:.4f}:brightness={spec.brightness:.4f}:saturation={spec.saturation:.4f}"
    if name == "boost":
        c = 1.0 + 0.25 * strength
        sat = 1.0 + 0.35 * strength
        return f"eq=contrast={c:.4f}:saturation={sat:.4f}"
    if name == "darken":
        b = -0.25 * strength
        return f"eq=brightness={b:.4f}"
    if name == "lighten":
        b = 0.25 * strength
        return f"eq=brightness={b:.4f}"
    if name == "vignette":
        angle = (math.pi / 4.0) * max(0.1, strength)
        return f"vignette=angle={angle:.5f}"
    if name == "cinematic":
        s = max(0.05, min(1.0, strength))
        b = _lerp(0.0, -0.05, s)
        c = _lerp(1.0, 1.15, s)
        sat = _lerp(1.0, 1.2, s)
        gam = _lerp(1.0, 0.95, s)
        rs, gs, bs = _lerp(0.0, -0.1, s), _lerp(0.0, -0.05, s), _lerp(0.0, 0.15, s)
        rm, gm, bm = _lerp(0.0, 0.05, s), _lerp(0.0, -0.02, s), _lerp(0.0, 0.1, s)
        rh, gh, bh = _lerp(0.0, 0.1, s), _lerp(0.0, 0.05, s), _lerp(0.0, -0.05, s)
        toe = _lerp(0.05, 0.0, s)
        return (
            f"eq=brightness={b:.4f}:contrast={c:.4f}:saturation={sat:.4f}:gamma={gam:.4f},"
            f"colorbalance=rs={rs:.4f}:gs={gs:.4f}:bs={bs:.4f}:rm={rm:.4f}:gm={gm:.4f}:bm={bm:.4f}"
            f":rh={rh:.4f}:gh={gh:.4f}:bh={bh:.4f},"
            f"curves=m='0/0 0.05/{toe:.4f} 0.5/0.5 1/1'"
        )
    if name == "vintage":
        s = max(0.05, min(1.0, strength))
        sat = _lerp(1.0, 0.7, s)
        c = _lerp(1.0, 0.9, s)
        b = _lerp(0.0, 0.03, s)
        gam = _lerp(1.0, 1.1, s)
        rs, gs, bs = _lerp(0.0, 0.1, s), _lerp(0.0, 0.05, s), _lerp(0.0, -0.05, s)
        rh, gh, bh = _lerp(0.0, 0.05, s), _lerp(0.0, 0.02, s), _lerp(0.0, -0.03, s)
        lift = _lerp(0.0, 0.06, s)
        mid = _lerp(0.5, 0.52, s)
        hi = _lerp(1.0, 0.95, s)
        grain = max(1, int(round(12 * s)))
        return (
            f"eq=saturation={sat:.4f}:contrast={c:.4f}:brightness={b:.4f}:gamma={gam:.4f},"
            f"colorbalance=rs={rs:.4f}:gs={gs:.4f}:bs={bs:.4f}:rh={rh:.4f}:gh={gh:.4f}:bh={bh:.4f},"
            f"curves=m='0/{lift:.4f} 0.5/{mid:.4f} 1/{hi:.4f}',"
            f"noise=c0s={grain}:c0f=t"
        )
    if name == "dark_moody":
        s = max(0.05, min(1.0, strength))
        b = _lerp(0.0, -0.08, s)
        c = _lerp(1.0, 1.3, s)
        sat = _lerp(1.0, 0.8, s)
        gam = _lerp(1.0, 0.85, s)
        rs, gs, bs = _lerp(0.0, -0.05, s), _lerp(0.0, -0.05, s), _lerp(0.0, 0.1, s)
        rm, gm, bm = _lerp(0.0, -0.03, s), _lerp(0.0, -0.02, s), _lerp(0.0, 0.08, s)
        c15 = _lerp(0.15, 0.05, s)
        c50 = _lerp(0.5, 0.45, s)
        c85 = _lerp(0.85, 0.9, s)
        angle = (math.pi / 4.0) * max(0.1, s)
        return (
            f"eq=brightness={b:.4f}:contrast={c:.4f}:saturation={sat:.4f}:gamma={gam:.4f},"
            f"colorbalance=rs={rs:.4f}:gs={gs:.4f}:bs={bs:.4f}:rm={rm:.4f}:gm={gm:.4f}:bm={bm:.4f},"
            f"curves=m='0/0 0.15/{c15:.4f} 0.5/{c50:.4f} 0.85/{c85:.4f} 1/1',"
            f"vignette=angle={angle:.5f}"
        )
    if name == "film_grain":
        noise_s = max(1, int(round(max(0.05, strength) * 40)))
        return f"noise=c0s={noise_s}:c0f=t+u,eq=contrast=1.02"
    if name == "letterbox":
        ratio = spec.aspect_ratio if spec.aspect_ratio is not None else 2.35
        return letterbox_filter_expr(ratio)
    if name == "lut":
        assert spec.lut_id is not None
        lut_file = resolve_lut_path(spec.lut_id, effects_dir=effects_dir, local_luts=local_luts)
        return f"lut3d=file={filter_path(lut_file)}:interp=tetrahedral"
    raise ValueError(f"unsupported filter {name!r}")


def build_filter_graph(
    filters: Sequence[ClipFilterSpec],
    *,
    in_label: str,
    out_label: str,
    effects_dir: Path | None = None,
    local_luts: Mapping[str, Path] | None = None,
    preserve_alpha: bool = False,
) -> list[str]:
    """Build pure FFmpeg filter-graph statements applying ``filters`` from ``[in_label]`` to ``[out_label]``.

    When ``preserve_alpha=True`` (for overlay clips), alpha is split out before RGB/YUV color filters and
    re-merged afterwards so transparency is never stripped.
    """
    if not filters:
        return [f"[{in_label}]null[{out_label}]"]

    statements: list[str] = []
    if preserve_alpha:
        rgb_in = f"{out_label}_rgb0"
        alpha_in = f"{out_label}_a0"
        alpha_ext = f"{out_label}_aext"
        statements.append(f"[{in_label}]format=gbrap,split[{rgb_in}][{alpha_in}]")
        statements.append(f"[{alpha_in}]alphaextract,format=gray[{alpha_ext}]")
        cur = rgb_in
        statements.append(f"[{cur}]format=gbrp[{out_label}_c0]")
        cur = f"{out_label}_c0"
    else:
        statements.append(f"[{in_label}]format=gbrp[{out_label}_c0]")
        cur = f"{out_label}_c0"

    for idx, fspec in enumerate(filters):
        nxt = f"{out_label}_c{idx + 1}"
        if fspec.name == "lut" and fspec.strength < 1.0:
            lut_expr = build_single_filter_expr(fspec, effects_dir=effects_dir, local_luts=local_luts)
            orig = f"{out_label}_lo{idx}"
            graded = f"{out_label}_lg{idx}"
            lut_out = f"{out_label}_ll{idx}"
            statements.append(f"[{cur}]split[{orig}][{graded}]")
            statements.append(f"[{graded}]{lut_expr}[{lut_out}]")
            statements.append(f"[{lut_out}][{orig}]blend=all_mode=normal:all_opacity={fspec.strength:.4f}[{nxt}]")
        else:
            expr = build_single_filter_expr(fspec, effects_dir=effects_dir, local_luts=local_luts)
            statements.append(f"[{cur}]{expr},format=gbrp[{nxt}]")
        cur = nxt

    if preserve_alpha:
        rgb_final = f"{out_label}_rgbf"
        statements.append(f"[{cur}]format=rgba[{rgb_final}]")
        statements.append(f"[{rgb_final}][{alpha_ext}]alphamerge[{out_label}]")
    else:
        statements.append(f"[{cur}]format=yuv420p[{out_label}]")

    return statements
