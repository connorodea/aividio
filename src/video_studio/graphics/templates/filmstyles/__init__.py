"""Self-contained HTML/Canvas/JS film-style scene pack for `video_studio.graphics.render`.

Shared math, easing, deterministic PRNG, polyline truncation, and color helpers are adapted from
MIT-licensed code in lemomo-ai/lemo-opuscar (`core/lib.js`, `styles/swiss-motion/demo/ease.js`,
`styles/blueprint/demo/draw.js`, `styles/hologram-hud/demo/engine/hud.js`, Copyright (c) 2026 Lemomo / LemoLab).
Non-commercial prompts (CC-BY-NC), Clawd assets, and non-MIT fonts are strictly excluded.
"""

from __future__ import annotations

import json
import re
from typing import Any

from video_studio.graphics.scene import SceneSpec
from video_studio.graphics.templates.filmstyles.styles_part1 import STYLES_PART1
from video_studio.graphics.templates.filmstyles.styles_part2 import STYLES_PART2

STYLES: dict[str, dict[str, Any]] = {**STYLES_PART1, **STYLES_PART2}
STYLE_NAMES: tuple[str, ...] = tuple(STYLES.keys())
DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30
MAX_TITLE_CHARS = 200
MAX_LINES = 12
MAX_LINE_CHARS = 240
_HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_ALLOWED_PALETTE_KEYS = frozenset({"bg", "surface", "fg", "accent", "accent2", "muted", "paper", "ink"})
_ALLOWED_PARAM_KEYS = frozenset({"style", "title", "lines", "palette"})

_SHARED_JS = r"""
const TAU = Math.PI * 2;
const clamp = (x, a = 0, b = 1) => Math.max(a, Math.min(b, x));
const lerp = (a, b, t) => a + (b - a) * t;
const seg = (t, a, b) => (b <= a ? (t >= b ? 1 : 0) : clamp((t - a) / (b - a)));
const ss = (t) => { t = clamp(t); return t * t * (3 - 2 * t); };
const eio = (t) => { t = clamp(t); return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2; };
const eo = (t) => 1 - Math.pow(1 - clamp(t), 3);
const ei = (t) => Math.pow(clamp(t), 3);
const back = (t, s = 1.7) => { t = clamp(t) - 1; return 1 + t * t * ((s + 1) * t + s); };
const spring = (t, k = 7, z = 0.35) => {
  t = Math.max(0, t);
  return 1 - Math.exp(-z * k * t) * Math.cos(k * Math.sqrt(1 - z * z) * t * 1.6);
};
function mulberry(seed) {
  return function () {
    seed |= 0;
    seed = (seed + 0x6D2B79F5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
const hash = (n) => { n = Math.sin(n * 127.1 + 311.7) * 43758.5453; return n - Math.floor(n); };

function cubicBezier(x1, y1, x2, y2) {
  const bx = (u) => 3 * (1 - u) * (1 - u) * u * x1 + 3 * (1 - u) * u * u * x2 + u * u * u;
  const by = (u) => 3 * (1 - u) * (1 - u) * u * y1 + 3 * (1 - u) * u * u * y2 + u * u * u;
  return (t) => {
    if (t <= 0) return 0;
    if (t >= 1) return 1;
    let lo = 0, hi = 1, u = t;
    for (let i = 0; i < 24; i++) {
      const x = bx(u);
      if (Math.abs(x - t) < 1e-6) break;
      if (x < t) lo = u; else hi = u;
      u = (lo + hi) * 0.5;
    }
    return by(u);
  };
}
const swissEase = cubicBezier(0.7, 0, 0.2, 1);

function hex2rgb(hex) {
  let h = String(hex || '#000000').replace('#', '');
  if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
  const n = parseInt(h, 16) || 0;
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}
function rgba(hex, a) {
  const [r, gg, b] = hex2rgb(hex);
  return `rgba(${r},${gg},${b},${clamp(a)})`;
}
function mix(h1, h2, t) {
  const a = hex2rgb(h1), b = hex2rgb(h2);
  const c = a.map((v, i) => Math.round(lerp(v, b[i], clamp(t))));
  return `rgb(${c[0]},${c[1]},${c[2]})`;
}
function rr(g, x, y, w, h, r) {
  const rad = Math.max(0, Math.min(r, w * 0.5, h * 0.5));
  g.beginPath();
  g.roundRect(x, y, w, h, rad);
}
function hudCorners(g, x0, y0, x1, y1, L) {
  g.beginPath();
  g.moveTo(x0, y0 + L); g.lineTo(x0, y0); g.lineTo(x0 + L, y0);
  g.moveTo(x1 - L, y0); g.lineTo(x1, y0); g.lineTo(x1, y0 + L);
  g.moveTo(x1, y1 - L); g.lineTo(x1, y1); g.lineTo(x1 - L, y1);
  g.moveTo(x0 + L, y1); g.lineTo(x0, y1); g.lineTo(x0, y1 - L);
  g.stroke();
}
function polyLen(pts) {
  let L = 0;
  for (let i = 1; i < pts.length; i++) L += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]);
  return L;
}
function truncPoly(pts, u) {
  if (u >= 1) return [pts, null];
  if (u <= 0 || pts.length < 2) return [[], null];
  const target = polyLen(pts) * u;
  let acc = 0;
  const out = [pts[0]];
  for (let i = 1; i < pts.length; i++) {
    const l = Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]);
    if (acc + l >= target) {
      const k = (target - acc) / (l || 1);
      const q = [pts[i - 1][0] + (pts[i][0] - pts[i - 1][0]) * k, pts[i - 1][1] + (pts[i][1] - pts[i - 1][1]) * k];
      out.push(q);
      return [out, q];
    }
    acc += l;
    out.push(pts[i]);
  }
  return [out, pts[pts.length - 1]];
}
function strokePoly(g, pts) {
  if (!pts || pts.length < 2) return;
  g.beginPath();
  for (let i = 0; i < pts.length; i++) {
    if (i === 0) g.moveTo(pts[i][0], pts[i][1]);
    else g.lineTo(pts[i][0], pts[i][1]);
  }
  g.stroke();
}
function wrapText(g, text, maxW, maxLines) {
  const words = String(text || '').trim().split(/\s+/).filter(Boolean);
  if (!words.length) return [''];
  const out = [];
  let line = words[0];
  for (let i = 1; i < words.length; i++) {
    const test = line + ' ' + words[i];
    if (g.measureText(test).width <= maxW) {
      line = test;
    } else {
      out.push(line);
      line = words[i];
      if (out.length >= maxLines - 1) {
        const rest = [line, ...words.slice(i + 1)].join(' ');
        line = rest;
        break;
      }
    }
  }
  out.push(line);
  return out.slice(0, maxLines);
}
"""


def resolve_palette(style_id: str, override: dict[str, str] | list[str] | None) -> dict[str, str]:
    """Merge an optional validated palette override onto the style's built-in palette."""
    base = dict(STYLES[style_id]["palette"])
    if override is None:
        return base
    if isinstance(override, list):
        keys = ("bg", "fg", "accent", "accent2", "surface", "muted")
        for key, color in zip(keys, override, strict=False):
            base[key] = color
        return base
    alias = {"paper": "bg", "ink": "fg"}
    for key, color in override.items():
        base[alias.get(key, key)] = color
    return base


def build_html(
    *,
    style_id: str,
    title: str,
    lines: list[str],
    palette: dict[str, str],
    duration_s: float,
    width: int,
    height: int,
) -> str:
    """Build a self-contained sandbox-safe HTML document for the given filmstyle."""
    style = STYLES[style_id]
    payload = {
        "template": style_id,
        "title": title,
        "lines": lines,
        "palette": palette,
        "duration_s": duration_s,
        "width": width,
        "height": height,
    }
    safe_json = (
        json.dumps(payload, sort_keys=True, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    render_js = str(style["render_js"])
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  html, body {{ margin: 0; padding: 0; width: 100%; height: 100%; overflow: hidden; background: {palette["bg"]}; }}
  canvas {{ display: block; width: {width}px; height: {height}px; }}
</style>
</head>
<body>
<canvas id="stage" width="{width}" height="{height}"></canvas>
<script>
(() => {{
  const CFG = {safe_json};
  const cv = document.getElementById("stage");
  const ctx = cv.getContext("2d");
  const W = CFG.width;
  const H = CFG.height;
  const DUR = CFG.duration_s;
{_SHARED_JS}
{render_js}
  window.__vsSeek = (t) => {{
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalAlpha = 1;
    ctx.globalCompositeOperation = "source-over";
    ctx.shadowBlur = 0;
    ctx.shadowColor = "transparent";
    ctx.setLineDash([]);
    renderStyle(ctx, W, H, Math.max(0, Number(t) || 0), DUR, CFG);
  }};
  window.__vsSeek(0);
}})();
</script>
</body>
</html>
"""


def list_filmstyles() -> list[dict[str, Any]]:
    """Return metadata for all 12 built-in MIT film-style scene templates."""
    return [
        {
            "id": style_id,
            "summary": str(STYLES[style_id]["summary"]),
            "default_palette": dict(STYLES[style_id]["palette"]),
            "license": "MIT (adapted from lemomo-ai/lemo-opuscar)",
        }
        for style_id in STYLE_NAMES
    ]


def validate_filmstyle_params(params: dict[str, Any]) -> None:
    """Validate `SceneSpec.params` for the `filmstyles` scene pack, raising `ValueError` on invalid inputs."""
    if not isinstance(params, dict):
        raise ValueError("filmstyles params must be a JSON object")
    unknown = sorted(set(params) - _ALLOWED_PARAM_KEYS)
    if unknown:
        raise ValueError(f"unknown filmstyles params: {', '.join(unknown)}")
    style = params.get("style")
    if not isinstance(style, str) or style not in STYLES:
        raise ValueError(f"style must be one of: {', '.join(STYLE_NAMES)}")
    title = params.get("title")
    if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE_CHARS:
        raise ValueError(f"title must be a non-empty string up to {MAX_TITLE_CHARS} characters")
    lines = params.get("lines")
    if not isinstance(lines, list) or len(lines) > MAX_LINES:
        raise ValueError(f"lines must be a list of at most {MAX_LINES} strings")
    for idx, line in enumerate(lines):
        if not isinstance(line, str) or not line.strip() or len(line) > MAX_LINE_CHARS:
            raise ValueError(f"lines[{idx}] must be a non-empty string up to {MAX_LINE_CHARS} characters")
    palette = params.get("palette")
    if palette is not None:
        if isinstance(palette, list):
            if not (2 <= len(palette) <= 6) or any(not isinstance(c, str) or not _HEX_COLOR.match(c) for c in palette):
                raise ValueError("palette list must contain 2-6 hex colors (#RGB or #RRGGBB)")
        elif isinstance(palette, dict):
            for k, v in palette.items():
                if k not in _ALLOWED_PALETTE_KEYS:
                    raise ValueError(f"unknown palette key: {k!r}")
                if not isinstance(v, str) or not _HEX_COLOR.match(v):
                    raise ValueError(f"palette[{k!r}] must be a hex color (#RGB or #RRGGBB)")
        else:
            raise ValueError("palette must be an object or array of hex colors")


def build_filmstyle_scene(
    *,
    style: str,
    title: str,
    lines: list[str],
    duration_s: float = 4.0,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    palette: dict[str, str] | list[str] | None = None,
) -> SceneSpec:
    """Create a validated `SceneSpec(template='filmstyles', ...)` for `graphics.render.render_scene`."""
    params: dict[str, Any] = {"style": style, "title": title, "lines": list(lines)}
    if palette is not None:
        params["palette"] = palette
    validate_filmstyle_params(params)
    return SceneSpec(
        template="filmstyles",
        params=params,
        width=width,
        height=height,
        fps=fps,
        duration_s=duration_s,
    )


def render_document(spec: SceneSpec) -> str:
    """Compile a `SceneSpec(template='filmstyles', ...)` into sandbox-ready HTML."""
    params = dict(spec.params)
    validate_filmstyle_params(params)
    style_id = str(params["style"])
    palette = resolve_palette(style_id, params.get("palette"))
    return build_html(
        style_id=style_id,
        title=str(params["title"]),
        lines=[str(x) for x in params["lines"]],
        palette=palette,
        duration_s=float(spec.duration_s),
        width=int(spec.width),
        height=int(spec.height),
    )
