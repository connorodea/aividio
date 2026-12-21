"""2D pixel-art scene pack (`template="pixelfx"`) built on vendored patch-gg/pixelfx (MIT, JavaScript).

Compiles declarative specs for three built-in pixel-art templates (`pixel_title`, `pixel_scene`, `pixel_transition`)
directly for the canonical sandboxed headless-Chromium renderer (`video_studio.graphics.render.render_scene`).
No caller-supplied code is ever executed, no remote fetches occur, and the non-MIT Patch Pixel font is excluded.

Distinct from `pixel_magnifier_v1.js` (which is a Three.js WebGL orthographic zoom lens over an 8x8 RGB crop):
`pixelfx` provides 2D Canvas bitmap typography, sprite scenes, weather ambiance, and pixel-grid transitions through
the exact same `graphics.render` sandbox.
"""

from __future__ import annotations

import base64
import copy
import json
import math
import re
from pathlib import Path
from typing import Any

from video_studio.graphics.scene import MAX_DURATION_S, MAX_FPS, MAX_HEIGHT, MAX_WIDTH, SceneSpec

ASSETS_DIR = Path(__file__).resolve().parents[1] / "vendor" / "pixelfx"
LICENSE_FILE = ASSETS_DIR / "LICENSE"
NOTICE_FILE = ASSETS_DIR / "NOTICE.md"

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30
DEFAULT_DURATION_S = 3.0
DEFAULT_SEED = 1
MIN_DIMENSION = 64
MAX_PIXEL_SCALE = 12
MAX_SEED = 2_147_483_647

BACKDROPS = ("sky", "dark", "ground", "light", "black")
TITLE_ANIMATIONS = ("bounce", "typewriter", "wave", "glitch")
WEATHER_EFFECTS: dict[str, str] = {
    "aurora": "fx/weather/aurora.js",
    "fireflies": "fx/weather/fireflies.js",
    "rain": "fx/weather/rain.js",
    "shooting_stars": "fx/weather/shooting-stars.js",
    "snow": "fx/weather/snow.js",
}
TITLE_EFFECTS: dict[str, str] = {
    **WEATHER_EFFECTS,
    "confetti": "fx/ui/confetti.js",
}
SCENE_SPRITES: dict[str, str | None] = {
    "bat": "fx/critters/bat.js",
    "bird": "fx/critters/bird.js",
    "butterfly": "fx/critters/butterfly.js",
    "ghost": "fx/critters/ghost.js",
    "slime": "fx/critters/slime.js",
    "wisp": "fx/critters/wisp.js",
    "campfire": "fx/fire/campfire.js",
    "coin": "fx/pickups/coin-spin.js",
    "gem": "fx/pickups/gem-spin.js",
    "confetti": "fx/ui/confetti.js",
    "hero": None,  # drawn with pixelfx core actor (HERO / drawActor)
}
TRANSITION_STYLES: dict[str, str] = {
    "diamond_wipe": "fx/transitions/diamond-wipe.js",
    "iris": "fx/transitions/iris.js",
    "star_iris": "fx/transitions/star-iris.js",
    "blinds": "fx/transitions/blinds.js",
    "burn_away": "fx/transitions/burn-away.js",
    "crt_off": "fx/transitions/crt-off.js",
    "glitch_wipe": "fx/transitions/glitch-wipe.js",
    "pixel_dissolve": "fx/transitions/pixel-dissolve.js",
}

DEFAULT_SCENE_SPRITES: list[dict[str, Any]] = [
    {"kind": "campfire", "x": 0.5, "y": 0.78},
    {"kind": "slime", "x": 0.28, "y": 0.80},
    {"kind": "bat", "x": 0.68, "y": 0.34},
]

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_IMPORT_RE = re.compile(r"""(\b(?:import|export)\s+[^'"]*?\bfrom\s+)(['"])([^'"]+)\2""")
_TOP_LEVEL_KEYS = frozenset(
    {"template", "params", "width", "height", "fps", "duration_s", "seed", "pixel_scale", "transparent"}
)

_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "id": "pixel_title",
        "summary": "Animated pixel-art title card with bitmap typography, glow, and optional pixelfx ambiance.",
        "params": {
            "type": "object",
            "additionalProperties": False,
            "required": ["title"],
            "properties": {
                "title": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 48,
                    "description": "Primary pixel-art headline rendered with pixelfx 5x7 bitmap font.",
                },
                "subtitle": {
                    "type": "string",
                    "maxLength": 64,
                    "default": "",
                    "description": "Optional secondary line rendered with pixelfx 3x5 bitmap font.",
                },
                "backdrop": {
                    "type": "string",
                    "enum": list(BACKDROPS),
                    "default": "sky",
                },
                "effect": {
                    "type": "string",
                    "enum": ["none", *TITLE_EFFECTS.keys()],
                    "default": "fireflies",
                },
                "animation": {
                    "type": "string",
                    "enum": list(TITLE_ANIMATIONS),
                    "default": "bounce",
                },
                "color": {
                    "type": "string",
                    "pattern": "^#[0-9a-fA-F]{6}$",
                    "default": "#ffe066",
                },
                "accent": {
                    "type": "string",
                    "pattern": "^#[0-9a-fA-F]{6}$",
                    "default": "#3cc8ff",
                },
                "outline": {
                    "type": "string",
                    "pattern": "^#[0-9a-fA-F]{6}$",
                    "default": "#141019",
                },
                "scale": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 6,
                    "default": 2,
                },
                "glow": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 2.0,
                    "default": 1.0,
                },
            },
        },
    },
    {
        "id": "pixel_scene",
        "summary": "2D pixel-art scene combining bundled pixelfx sprites, weather ambiance, and an optional caption.",
        "params": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "backdrop": {
                    "type": "string",
                    "enum": list(BACKDROPS),
                    "default": "ground",
                },
                "weather": {
                    "type": "string",
                    "enum": ["none", *WEATHER_EFFECTS.keys()],
                    "default": "fireflies",
                },
                "ground_y": {
                    "type": "number",
                    "minimum": 0.2,
                    "maximum": 0.95,
                    "default": 0.78,
                },
                "caption": {
                    "type": "string",
                    "maxLength": 64,
                    "default": "",
                },
                "sprites": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 8,
                    "default": DEFAULT_SCENE_SPRITES,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["kind"],
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": list(SCENE_SPRITES.keys()),
                            },
                            "x": {"type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.5},
                            "y": {"type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.65},
                            "flip": {"type": "boolean", "default": False},
                            "light": {"type": "number", "minimum": 0.0, "maximum": 2.0, "default": 1.0},
                            "phase": {"type": "number", "minimum": 0.0, "maximum": 10.0, "default": 0.0},
                            "seed": {"type": "integer", "minimum": 0, "maximum": MAX_SEED},
                            "palette": {
                                "type": "array",
                                "minItems": 3,
                                "maxItems": 8,
                                "items": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
                            },
                        },
                    },
                },
            },
        },
    },
    {
        "id": "pixel_transition",
        "summary": "Full-screen pixel-art transition wipe powered by pixelfx transition effects.",
        "params": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "style": {
                    "type": "string",
                    "enum": list(TRANSITION_STYLES.keys()),
                    "default": "diamond_wipe",
                },
                "color": {
                    "type": "string",
                    "pattern": "^#[0-9a-fA-F]{6}$",
                    "default": "#0b0a10",
                },
                "from_backdrop": {
                    "type": "string",
                    "enum": list(BACKDROPS),
                    "default": "sky",
                },
                "to_backdrop": {
                    "type": "string",
                    "enum": list(BACKDROPS),
                    "default": "ground",
                },
                "palette": {
                    "type": "array",
                    "minItems": 3,
                    "maxItems": 8,
                    "items": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
                },
                "label_from": {
                    "type": "string",
                    "maxLength": 32,
                    "default": "",
                },
                "label_to": {
                    "type": "string",
                    "maxLength": 32,
                    "default": "",
                },
            },
        },
    },
)

_TEMPLATE_BY_ID: dict[str, dict[str, Any]] = {t["id"]: t for t in _TEMPLATES}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _check_hex(value: Any, path: str, errors: list[dict[str, str]]) -> None:
    if not isinstance(value, str) or _HEX_COLOR_RE.fullmatch(value) is None:
        errors.append({"path": path, "message": "must be a 6-digit hex color like #ffe066"})


def _check_palette(value: Any, path: str, errors: list[dict[str, str]]) -> None:
    if not isinstance(value, list) or not (3 <= len(value) <= 8):
        errors.append({"path": path, "message": "must be a list of 3 to 8 hex colors"})
        return
    for idx, item in enumerate(value):
        _check_hex(item, f"{path}/{idx}", errors)


def _validate_pixel_title(params: dict[str, Any], errors: list[dict[str, str]]) -> None:
    allowed = {"title", "subtitle", "backdrop", "effect", "animation", "color", "accent", "outline", "scale", "glow"}
    for key in sorted(set(params) - allowed):
        errors.append({"path": f"/params/{key}", "message": "unknown parameter"})
    title = params.get("title")
    if not isinstance(title, str) or not (1 <= len(title.strip()) <= 48) or len(title) > 48:
        errors.append({"path": "/params/title", "message": "required non-empty string (1..48 characters)"})
    if "subtitle" in params:
        sub = params["subtitle"]
        if not isinstance(sub, str) or len(sub) > 64:
            errors.append({"path": "/params/subtitle", "message": "must be a string of at most 64 characters"})
    if "backdrop" in params and params["backdrop"] not in BACKDROPS:
        errors.append({"path": "/params/backdrop", "message": f"must be one of {', '.join(BACKDROPS)}"})
    valid_effects = ("none", *TITLE_EFFECTS.keys())
    if "effect" in params and params["effect"] not in valid_effects:
        errors.append({"path": "/params/effect", "message": f"must be one of {', '.join(valid_effects)}"})
    if "animation" in params and params["animation"] not in TITLE_ANIMATIONS:
        errors.append({"path": "/params/animation", "message": f"must be one of {', '.join(TITLE_ANIMATIONS)}"})
    for color_key in ("color", "accent", "outline"):
        if color_key in params:
            _check_hex(params[color_key], f"/params/{color_key}", errors)
    if "scale" in params and (not _is_int(params["scale"]) or not 1 <= params["scale"] <= 6):
        errors.append({"path": "/params/scale", "message": "must be an integer between 1 and 6"})
    if "glow" in params and (not _is_number(params["glow"]) or not 0.0 <= float(params["glow"]) <= 2.0):
        errors.append({"path": "/params/glow", "message": "must be a number between 0 and 2"})


def _validate_pixel_scene(params: dict[str, Any], errors: list[dict[str, str]]) -> None:
    allowed = {"backdrop", "weather", "ground_y", "caption", "sprites"}
    for key in sorted(set(params) - allowed):
        errors.append({"path": f"/params/{key}", "message": "unknown parameter"})
    if "backdrop" in params and params["backdrop"] not in BACKDROPS:
        errors.append({"path": "/params/backdrop", "message": f"must be one of {', '.join(BACKDROPS)}"})
    valid_weather = ("none", *WEATHER_EFFECTS.keys())
    if "weather" in params and params["weather"] not in valid_weather:
        errors.append({"path": "/params/weather", "message": f"must be one of {', '.join(valid_weather)}"})
    if "ground_y" in params and (not _is_number(params["ground_y"]) or not 0.2 <= float(params["ground_y"]) <= 0.95):
        errors.append({"path": "/params/ground_y", "message": "must be a number between 0.2 and 0.95"})
    if "caption" in params:
        cap = params["caption"]
        if not isinstance(cap, str) or len(cap) > 64:
            errors.append({"path": "/params/caption", "message": "must be a string of at most 64 characters"})
    if "sprites" in params:
        sprites = params["sprites"]
        if not isinstance(sprites, list) or not (1 <= len(sprites) <= 8):
            errors.append({"path": "/params/sprites", "message": "must be a list of 1 to 8 sprites"})
            return
        sprite_keys = {"kind", "x", "y", "flip", "light", "phase", "seed", "palette"}
        for idx, item in enumerate(sprites):
            base = f"/params/sprites/{idx}"
            if not isinstance(item, dict):
                errors.append({"path": base, "message": "sprite must be an object"})
                continue
            for key in sorted(set(item) - sprite_keys):
                errors.append({"path": f"{base}/{key}", "message": "unknown sprite field"})
            if item.get("kind") not in SCENE_SPRITES:
                errors.append({"path": f"{base}/kind", "message": f"must be one of {', '.join(SCENE_SPRITES.keys())}"})
            for coord in ("x", "y"):
                if coord in item and (not _is_number(item[coord]) or not 0.0 <= float(item[coord]) <= 1.0):
                    errors.append({"path": f"{base}/{coord}", "message": "must be a number between 0 and 1"})
            if "flip" in item and not isinstance(item["flip"], bool):
                errors.append({"path": f"{base}/flip", "message": "must be a boolean"})
            if "light" in item and (not _is_number(item["light"]) or not 0.0 <= float(item["light"]) <= 2.0):
                errors.append({"path": f"{base}/light", "message": "must be a number between 0 and 2"})
            if "phase" in item and (not _is_number(item["phase"]) or not 0.0 <= float(item["phase"]) <= 10.0):
                errors.append({"path": f"{base}/phase", "message": "must be a number between 0 and 10"})
            if "seed" in item and (not _is_int(item["seed"]) or not 0 <= item["seed"] <= MAX_SEED):
                errors.append({"path": f"{base}/seed", "message": f"must be an integer between 0 and {MAX_SEED}"})
            if "palette" in item:
                _check_palette(item["palette"], f"{base}/palette", errors)


def _validate_pixel_transition(params: dict[str, Any], errors: list[dict[str, str]]) -> None:
    allowed = {"style", "color", "from_backdrop", "to_backdrop", "palette", "label_from", "label_to"}
    for key in sorted(set(params) - allowed):
        errors.append({"path": f"/params/{key}", "message": "unknown parameter"})
    if "style" in params and params["style"] not in TRANSITION_STYLES:
        errors.append({"path": "/params/style", "message": f"must be one of {', '.join(TRANSITION_STYLES.keys())}"})
    if "color" in params:
        _check_hex(params["color"], "/params/color", errors)
    for key in ("from_backdrop", "to_backdrop"):
        if key in params and params[key] not in BACKDROPS:
            errors.append({"path": f"/params/{key}", "message": f"must be one of {', '.join(BACKDROPS)}"})
    if "palette" in params:
        _check_palette(params["palette"], "/params/palette", errors)
    for key in ("label_from", "label_to"):
        if key in params and (not isinstance(params[key], str) or len(params[key]) > 32):
            errors.append({"path": f"/params/{key}", "message": "must be a string of at most 32 characters"})


def _collect_module_graph(entry_paths: list[str]) -> dict[str, str]:
    """Resolve vendored pixelfx ES module closure and map `@pixelfx/<rel>` -> `data:text/javascript;base64,...`."""
    visited: dict[str, str] = {}
    queue = list(entry_paths)
    root = ASSETS_DIR.resolve()
    while queue:
        rel = queue.pop(0)
        if rel in visited:
            continue
        file_path = (root / rel).resolve()
        if not file_path.is_relative_to(root) or not file_path.is_file():
            raise FileNotFoundError(f"vendored pixelfx module missing: {rel}")
        source = file_path.read_text(encoding="utf-8")

        def rewrite(match: re.Match[str], current_dir: Path = file_path.parent, current_rel: str = rel) -> str:
            prefix, quote, specifier = match.group(1), match.group(2), match.group(3)
            if specifier.startswith("."):
                target = (current_dir / specifier).resolve()
                if not target.is_relative_to(root) or not target.is_file():
                    raise FileNotFoundError(f"vendored pixelfx import missing: {specifier} from {current_rel}")
                target_rel = target.relative_to(root).as_posix()
                if target_rel not in visited:
                    queue.append(target_rel)
                return f"{prefix}{quote}@pixelfx/{target_rel}{quote}"
            return match.group(0)

        rewritten = _IMPORT_RE.sub(rewrite, source)
        encoded = base64.b64encode(rewritten.encode("utf-8")).decode("ascii")
        visited[rel] = f"data:text/javascript;base64,{encoded}"
    return {f"@pixelfx/{rel}": url for rel, url in sorted(visited.items())}


def _safe_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).replace("<", "\\u003c").replace("</", "<\\/")


def _compute_grid(width: int, height: int, pixel_scale: int | None) -> tuple[int, int, int]:
    scale = pixel_scale if pixel_scale is not None else max(1, min(MAX_PIXEL_SCALE, round(min(width, height) / 180)))
    grid_w = max(64, math.ceil(width / scale))
    grid_h = max(64, math.ceil(height / scale))
    return grid_w, grid_h, scale


def _render_module_js(template: str, imports: dict[str, str], config: dict[str, Any]) -> str:
    """Build the ES module runner script for one of the three built-in templates."""
    import_lines = [
        "import { createFrame, clearFrame, createFx, composite, painterFor, backdrop, FONTS, textWidth, rasterText, "
        'hex, mix, clamp, ease, sparkle, drawActor, HERO, HERO_PAL } from "@pixelfx/core/index.js";'
    ]
    for alias, mod_rel in sorted(imports.items()):
        import_lines.append(f'import * as {alias} from "@pixelfx/{mod_rel}";')
    imports_block = "\n".join(import_lines)
    cfg_json = _safe_json(config)

    if template == "pixel_title":
        fx_ref = "fx_bg" if "fx_bg" in imports else "null"
        body = f"""
const CFG = {cfg_json};
const BG_MOD = {fx_ref};
const W = CFG.width, H = CFG.height, GW = CFG.grid_w, GH = CFG.grid_h;
const canvas = document.getElementById("c");
canvas.width = W; canvas.height = H;
const ctx = canvas.getContext("2d");
ctx.imageSmoothingEnabled = false;

const off = document.createElement("canvas");
off.width = GW; off.height = GH;
const octx = off.getContext("2d");
const imgData = octx.createImageData(GW, GH);
const frame = createFrame(GW, GH);
const bgBuf = CFG.transparent ? null : backdrop(CFG.backdrop, GW, GH, Math.round(GH * 0.78));

function wrapWords(text, fontName, scale, maxW) {{
  const words = String(text).trim().split(/\\s+/).filter(Boolean);
  if (!words.length) return [""];
  const lines = [];
  let line = words[0];
  for (let i = 1; i < words.length; i++) {{
    const candidate = line + " " + words[i];
    if (textWidth(candidate, fontName) * scale <= maxW) {{
      line = candidate;
    }} else {{
      lines.push(line);
      line = words[i];
    }}
  }}
  lines.push(line);
  return lines;
}}

function drawScaledChar(p, ch, fontName, x0, y0, scale, fillC, outlineC, glowC, glowAmt) {{
  const F = FONTS[fontName];
  const g = F.glyphs[ch] ?? F.glyphs[ch.toUpperCase()];
  if (!g) return F.space * scale;
  for (let r = 0; r < F.h; r++) {{
    for (let c = 0; c < g.w; c++) {{
      if (!g.rows[r][c]) continue;
      const px = Math.round(x0 + c * scale);
      const py = Math.round(y0 + r * scale);
      for (let oy = -1; oy <= scale; oy++) {{
        for (let ox = -1; ox <= scale; ox++) {{
          if (ox >= 0 && ox < scale && oy >= 0 && oy < scale) continue;
          p.px(px + ox, py + oy, outlineC);
        }}
      }}
    }}
  }}
  for (let r = 0; r < F.h; r++) {{
    for (let c = 0; c < g.w; c++) {{
      if (!g.rows[r][c]) continue;
      const px = Math.round(x0 + c * scale);
      const py = Math.round(y0 + r * scale);
      for (let sy = 0; sy < scale; sy++) {{
        for (let sx = 0; sx < scale; sx++) {{
          p.px(px + sx, py + sy, fillC);
        }}
      }}
    }}
  }}
  if (glowAmt > 0) {{
    p.glow(x0 + (g.w * scale) / 2, y0 + (F.h * scale) / 2, 5 + scale * 4, glowC, 0.22 * glowAmt);
  }}
  return g.w * scale;
}}

const titleScale = CFG.scale;
const maxLineW = Math.max(40, GW - 16);
const titleLines = wrapWords(CFG.title, "big", titleScale, maxLineW);
const subScale = Math.max(1, Math.min(2, titleScale - 1));
const subLines = CFG.subtitle ? wrapWords(CFG.subtitle, "mini", subScale, maxLineW) : [];
const primaryC = hex(CFG.color), accentC = hex(CFG.accent), outlineC = hex(CFG.outline), whiteC = hex("#ffffff");

function makeBgFx() {{
  if (!BG_MOD) return null;
  const originY = BG_MOD.meta?.origin?.[1] ?? 170;
  const isSky = originY >= 178;
  const fy = isSky ? Math.min(GH, 180) : Math.round(GH * 0.88);
  return createFx(BG_MOD, {{ x: Math.round(GW / 2), y: fy, seed: CFG.seed, light: CFG.glow }});
}}

let bgFx = makeBgFx();
let prevT = 0;

window.__vsSeek = (t) => {{
  if (t < prevT || t === 0) {{
    bgFx = makeBgFx();
    prevT = 0;
  }}
  const dt = t - prevT;
  if (bgFx && dt > 0) bgFx.update(dt);
  prevT = t;

  clearFrame(frame);
  if (bgFx) bgFx.draw(frame, "back");
  if (bgFx) bgFx.draw(frame, "front");

  const p = painterFor(frame);
  p.lightK = CFG.glow;

  const lineH = FONTS.big.h * titleScale + titleScale * 3;
  const subLineH = FONTS.mini.h * subScale + subScale * 3;
  const totalH = titleLines.length * lineH + (subLines.length ? 8 + subLines.length * subLineH : 0);
  let curY = Math.round((GH - totalH) / 2);

  let charIdx = 0;
  const totalChars = Math.max(1, titleLines.join("").replace(/\\s+/g, "").length);

  for (const line of titleLines) {{
    const lw = textWidth(line, "big") * titleScale;
    let cx = Math.round((GW - lw) / 2);
    for (const ch of line) {{
      if (ch === " ") {{
        cx += (FONTS.big.space + FONTS.big.gap) * titleScale;
        continue;
      }}
      const idx = charIdx++;
      let dx = 0, dy = 0, visible = true, fill = primaryC;
      if (CFG.animation === "bounce") {{
        const delay = idx * 0.055;
        const u = clamp((t - delay) / 0.42);
        visible = u > 0;
        const drop = (1 - ease.outBack(u, 2.2)) * -26;
        const idle = u >= 1 ? Math.sin(t * 4.2 + idx * 0.6) * 1.6 : 0;
        dy = drop + idle;
        if (u > 0.7 && u < 0.98) fill = mix(primaryC, whiteC, 0.55);
      }} else if (CFG.animation === "typewriter") {{
        const revealEnd = Math.min(CFG.duration_s * 0.65, Math.max(0.5, totalChars * 0.08));
        const threshold = (idx / totalChars) * revealEnd;
        visible = t >= threshold;
        if (t >= threshold && t < threshold + 0.14) {{
          fill = whiteC;
          sparkle(p, cx + 2 * titleScale, curY + 2 * titleScale, 4, whiteC, accentC, 0.6 * CFG.glow);
        }}
      }} else if (CFG.animation === "wave") {{
        dy = Math.sin(t * 5.2 - idx * 0.55) * (2.5 + titleScale * 0.8);
        const shimmer = 0.5 + 0.5 * Math.sin(t * 6.0 - idx * 0.7);
        fill = mix(primaryC, whiteC, shimmer > 0.78 ? 0.5 : 0);
      }} else if (CFG.animation === "glitch") {{
        const pulse = Math.sin(t * 17 + idx * 3.1);
        if (pulse > 0.82) {{
          dx = (idx % 2 === 0 ? 1 : -1) * (2 + titleScale);
          fill = accentC;
        }} else if (pulse < -0.88) {{
          dy = -1;
          fill = whiteC;
        }}
      }}
      const w = visible
        ? drawScaledChar(p, ch, "big", cx + dx, curY + dy, titleScale, fill, outlineC, accentC, CFG.glow)
        : (FONTS.big.glyphs[ch] ?? FONTS.big.glyphs[ch.toUpperCase()] ?? {{ w: FONTS.big.space }}).w * titleScale;
      cx += w + FONTS.big.gap * titleScale;
    }}
    if (CFG.animation === "typewriter" && Math.floor(t * 4) % 2 === 0 && line === titleLines[titleLines.length - 1]) {{
      p.rect(cx + 1, curY, Math.max(2, titleScale), FONTS.big.h * titleScale, accentC);
    }}
    curY += lineH;
  }}

  if (subLines.length) {{
    curY += 6;
    const subAlpha = clamp((t - 0.35) / 0.45);
    if (subAlpha > 0) {{
      for (const sline of subLines) {{
        const slw = textWidth(sline, "mini") * subScale;
        let sx = Math.round((GW - slw) / 2);
        const slide = (1 - ease.outCubic(subAlpha)) * 8;
        for (const ch of sline) {{
          if (ch === " ") {{
            sx += (FONTS.mini.space + FONTS.mini.gap) * subScale;
            continue;
          }}
          const w = drawScaledChar(
            p, ch, "mini", sx, curY + slide, subScale, accentC, outlineC, accentC, CFG.glow * 0.5
          );
          sx += w + FONTS.mini.gap * subScale;
        }}
        curY += subLineH;
      }}
    }}
  }}

  // Periodic pixel sparkle glints around the title frame
  const glintPhase = (t * 1.4) % 1;
  const glintA = Math.sin(Math.PI * glintPhase);
  if (glintA > 0.15 && CFG.glow > 0) {{
    sparkle(p, Math.round(GW * 0.2), Math.round(GH * 0.35), 2 + 3 * glintA, whiteC, accentC, 0.5 * glintA * CFG.glow);
    sparkle(
      p, Math.round(GW * 0.8), Math.round(GH * 0.62), 2 + 2.5 * glintA, whiteC, primaryC, 0.5 * glintA * CFG.glow
    );
  }}

  composite(frame, imgData.data, bgBuf, CFG.glow);
  octx.putImageData(imgData, 0, 0);
  ctx.clearRect(0, 0, W, H);
  ctx.drawImage(off, 0, 0, W, H);
}};
window.__vsSeek(0);
"""
    elif template == "pixel_scene":
        weather_ref = "fx_weather" if "fx_weather" in imports else "null"
        sprite_map_entries = ", ".join(
            f"{json.dumps(kind)}: {alias}"
            for alias, kind in sorted((a, a[4:]) for a in imports if a.startswith("spr_"))
        )
        body = f"""
const CFG = {cfg_json};
const WEATHER_MOD = {weather_ref};
const SPRITE_MODS = {{ {sprite_map_entries} }};
const W = CFG.width, H = CFG.height, GW = CFG.grid_w, GH = CFG.grid_h;
const groundPx = Math.round(GH * CFG.ground_y);

const canvas = document.getElementById("c");
canvas.width = W; canvas.height = H;
const ctx = canvas.getContext("2d");
ctx.imageSmoothingEnabled = false;

const off = document.createElement("canvas");
off.width = GW; off.height = GH;
const octx = off.getContext("2d");
const imgData = octx.createImageData(GW, GH);
const frame = createFrame(GW, GH);
const bgBuf = CFG.transparent ? null : backdrop(CFG.backdrop, GW, GH, groundPx);
const outlineC = hex("#141019"), capC = hex("#fff6c4"), accentC = hex("#3cc8ff");

function buildActors() {{
  let weatherFx = null;
  if (WEATHER_MOD) {{
    const oy = WEATHER_MOD.meta?.origin?.[1] ?? 170;
    const wy = oy >= 178 ? Math.min(GH, 180) : Math.min(GH, groundPx + 6);
    weatherFx = createFx(WEATHER_MOD, {{ x: Math.round(GW / 2), y: wy, seed: CFG.seed }});
  }}
  const sprites = CFG.sprites.map((sp, idx) => {{
    const sx = Math.round(sp.x * GW);
    const sy = Math.round(sp.y * GH);
    if (sp.kind === "hero") {{
      return {{ kind: "hero", x: sx, y: sy, flip: !!sp.flip, phase: sp.phase || 0, light: sp.light ?? 1.0 }};
    }}
    const mod = SPRITE_MODS[sp.kind];
    const opts = {{
      x: sx,
      y: sy,
      flip: !!sp.flip,
      seed: sp.seed ?? (CFG.seed + idx * 17 + 1),
      light: sp.light ?? 1.0,
    }};
    if (sp.palette) opts.palette = sp.palette;
    const fx = createFx(mod, opts);
    const phase = sp.phase || 0;
    if (phase > 0) {{
      const steps = Math.max(1, Math.ceil(phase * 60));
      const stepDt = phase / steps;
      for (let i = 0; i < steps; i++) fx.update(stepDt);
    }}
    return {{ kind: sp.kind, x: sx, y: sy, fx }};
  }});
  sprites.sort((a, b) => a.y - b.y);
  return {{ weatherFx, sprites }};
}}

let state = buildActors();
let prevT = 0;

function drawCaption(p, text, t) {{
  if (!text) return;
  const scale = GW >= 240 ? 2 : 1;
  const tw = textWidth(text, "mini") * scale;
  const x0 = Math.round((GW - tw) / 2);
  const y0 = Math.round(10 + Math.sin(t * 3.0) * 1.0);
  p.rect(x0 - 4, y0 - 3, tw + 8, FONTS.mini.h * scale + 6, outlineC, 0.72);
  rasterText(text, "mini", (rx, ry) => {{
    for (let sy = 0; sy < scale; sy++)
      for (let sx = 0; sx < scale; sx++)
        p.px(x0 + rx * scale + sx, y0 + ry * scale + sy, capC);
  }});
  p.glow(GW / 2, y0 + 2 * scale, 18, accentC, 0.14);
}}

window.__vsSeek = (t) => {{
  if (t < prevT || t === 0) {{
    state = buildActors();
    prevT = 0;
  }}
  const dt = t - prevT;
  if (dt > 0) {{
    if (state.weatherFx) state.weatherFx.update(dt);
    for (const sp of state.sprites) {{
      if (sp.fx) sp.fx.update(dt);
    }}
  }}
  prevT = t;

  clearFrame(frame);
  if (state.weatherFx) state.weatherFx.draw(frame, "back");
  for (const sp of state.sprites) {{
    if (sp.fx) sp.fx.draw(frame, "back");
  }}
  for (const sp of state.sprites) {{
    if (sp.kind === "hero") {{
      const p = painterFor(frame);
      const bob = Math.round(Math.sin((t + sp.phase) * 4.5) * 1.2);
      p.place(sp.x, sp.y + bob, sp.flip, 0);
      drawActor(p, HERO, HERO_PAL, 0, -24);
    }} else if (sp.fx) {{
      sp.fx.draw(frame, "front");
    }}
  }}
  if (state.weatherFx) state.weatherFx.draw(frame, "front");
  if (CFG.caption) {{
    drawCaption(painterFor(frame), CFG.caption, t);
  }}

  composite(frame, imgData.data, bgBuf, 1);
  octx.putImageData(imgData, 0, 0);
  ctx.clearRect(0, 0, W, H);
  ctx.drawImage(off, 0, 0, W, H);
}};
window.__vsSeek(0);
"""
    else:  # pixel_transition
        body = f"""
const CFG = {cfg_json};
const W = CFG.width, H = CFG.height;
const TW = 320, TH = 180;

const canvas = document.getElementById("c");
canvas.width = W; canvas.height = H;
const ctx = canvas.getContext("2d");
ctx.imageSmoothingEnabled = false;

const off = document.createElement("canvas");
off.width = TW; off.height = TH;
const octx = off.getContext("2d");
const imgData = octx.createImageData(TW, TH);
const frame = createFrame(TW, TH);

const fromBg = CFG.transparent ? null : backdrop(CFG.from_backdrop, TW, TH, Math.round(TH * 0.78));
const toBg = CFG.transparent ? null : backdrop(CFG.to_backdrop, TW, TH, Math.round(TH * 0.78));
const labelC = hex("#fff6c4"), outlineC = hex("#141019");

function stampLabel(buf, text) {{
  if (!buf || !text) return buf;
  const copy = new Uint32Array(buf);
  const scale = 2;
  const tw = textWidth(text, "big") * scale;
  const x0 = Math.round((TW - tw) / 2);
  const y0 = Math.round((TH - FONTS.big.h * scale) / 2);
  rasterText(text, "big", (rx, ry) => {{
    for (let sy = -1; sy <= scale; sy++) {{
      for (let sx = -1; sx <= scale; sx++) {{
        const px = x0 + rx * scale + sx;
        const py = y0 + ry * scale + sy;
        if (px < 0 || py < 0 || px >= TW || py >= TH) continue;
        const inside = sx >= 0 && sx < scale && sy >= 0 && sy < scale;
        copy[py * TW + px] = inside ? labelC : outlineC;
      }}
    }}
  }});
  return copy;
}}

const fromBuf = stampLabel(fromBg, CFG.label_from);
const toBuf = stampLabel(toBg, CFG.label_to);

const nativeDuration = fx_trans.meta?.duration ?? 2.0;

function makeTransFx() {{
  const opts = {{ x: 0, y: 0, seed: CFG.seed, color: CFG.color }};
  if (CFG.palette) opts.palette = CFG.palette;
  return createFx(fx_trans, opts);
}}

let transFx = makeTransFx();
let prevNativeT = 0;

// Cover-scale the 320x180 pixel transition so both 9:16 portrait and 16:9 landscape fill 100% cleanly.
const scaleFactor = Math.max(W / TW, H / TH);
const drawW = Math.round(TW * scaleFactor);
const drawH = Math.round(TH * scaleFactor);
const drawX = Math.round((W - drawW) / 2);
const drawY = Math.round((H - drawH) / 2);

window.__vsSeek = (t) => {{
  const u = clamp(t / Math.max(1e-6, CFG.duration_s));
  const nativeT = u * nativeDuration;
  if (nativeT < prevNativeT || t === 0) {{
    transFx = makeTransFx();
    prevNativeT = 0;
  }}
  const dt = nativeT - prevNativeT;
  if (dt > 0) transFx.update(dt);
  prevNativeT = nativeT;

  clearFrame(frame);
  transFx.draw(frame, "back");
  transFx.draw(frame, "front");

  const activeBg = u < 0.5 ? fromBuf : toBuf;
  composite(frame, imgData.data, activeBg, 1);
  octx.putImageData(imgData, 0, 0);
  ctx.clearRect(0, 0, W, H);
  ctx.drawImage(off, drawX, drawY, drawW, drawH);
}};
window.__vsSeek(0);
"""

    return f"{imports_block}\n{body}"


PIXELFX_TEMPLATE_IDS: tuple[str, ...] = tuple(_TEMPLATE_BY_ID.keys())


def list_pixelfx_templates() -> list[dict[str, Any]]:
    """Return metadata and JSON schemas for the three built-in MIT pixelfx scene templates."""
    return copy.deepcopy(list(_TEMPLATES))


def validate_pixelfx_spec(spec: dict[str, Any]) -> None:
    """Validate a pixelfx scene specification, raising `ValueError` with structured field details on error."""
    errors: list[dict[str, str]] = []
    if not isinstance(spec, dict):
        raise ValueError("pixelfx spec must be a JSON object")

    for key in sorted(set(spec) - _TOP_LEVEL_KEYS):
        errors.append({"path": f"/{key}", "message": "unknown top-level field"})

    template = spec.get("template")
    if not isinstance(template, str) or template not in _TEMPLATE_BY_ID:
        known = ", ".join(_TEMPLATE_BY_ID)
        errors.append({"path": "/template", "message": f"must be one of {known}"})

    for dim_key, limit in (("width", MAX_WIDTH), ("height", MAX_HEIGHT)):
        if dim_key in spec:
            val = spec[dim_key]
            if not _is_int(val) or not (MIN_DIMENSION <= val <= limit):
                errors.append(
                    {"path": f"/{dim_key}", "message": f"must be an integer between {MIN_DIMENSION} and {limit}"}
                )
            elif val % 2 != 0:
                errors.append({"path": f"/{dim_key}", "message": "must be an even integer for yuv420p encoding"})

    if "fps" in spec:
        fps = spec["fps"]
        if not _is_int(fps) or not (1 <= fps <= MAX_FPS):
            errors.append({"path": "/fps", "message": f"must be an integer between 1 and {MAX_FPS}"})

    if "duration_s" in spec:
        dur = spec["duration_s"]
        if not _is_number(dur) or not (0.1 <= float(dur) <= MAX_DURATION_S):
            errors.append({"path": "/duration_s", "message": f"must be a number between 0.1 and {MAX_DURATION_S:g}"})

    if "seed" in spec:
        seed = spec["seed"]
        if not _is_int(seed) or not (0 <= seed <= MAX_SEED):
            errors.append({"path": "/seed", "message": f"must be an integer between 0 and {MAX_SEED}"})

    if "pixel_scale" in spec and spec["pixel_scale"] is not None:
        ps = spec["pixel_scale"]
        if not _is_int(ps) or not (1 <= ps <= MAX_PIXEL_SCALE):
            errors.append({"path": "/pixel_scale", "message": f"must be an integer between 1 and {MAX_PIXEL_SCALE}"})

    if "transparent" in spec and not isinstance(spec["transparent"], bool):
        errors.append({"path": "/transparent", "message": "must be a boolean"})

    params = spec.get("params", {})
    if not isinstance(params, dict):
        errors.append({"path": "/params", "message": "must be a JSON object"})
    elif template == "pixel_title":
        _validate_pixel_title(params, errors)
    elif template == "pixel_scene":
        _validate_pixel_scene(params, errors)
    elif template == "pixel_transition":
        _validate_pixel_transition(params, errors)

    if errors:
        detail = "; ".join(f"{e['path']}: {e['message']}" for e in errors)
        raise ValueError(f"invalid pixelfx spec: {detail}")


def build_pixelfx_html(spec: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Compile a validated pixelfx spec into a self-contained HTML document for `graphics.render`."""
    validate_pixelfx_spec(spec)
    template = spec["template"]
    params = spec.get("params", {})
    width = int(spec.get("width", DEFAULT_WIDTH))
    height = int(spec.get("height", DEFAULT_HEIGHT))
    fps = int(spec.get("fps", DEFAULT_FPS))
    duration_s = float(spec.get("duration_s", DEFAULT_DURATION_S))
    seed = int(spec.get("seed", DEFAULT_SEED))
    transparent = bool(spec.get("transparent", False))
    grid_w, grid_h, pixel_scale = _compute_grid(width, height, spec.get("pixel_scale"))

    entries = ["core/index.js"]
    imports: dict[str, str] = {}

    if template == "pixel_title":
        effect = params.get("effect", "fireflies")
        if effect != "none":
            rel = TITLE_EFFECTS[effect]
            entries.append(rel)
            imports["fx_bg"] = rel
        config: dict[str, Any] = {
            "width": width,
            "height": height,
            "grid_w": grid_w,
            "grid_h": grid_h,
            "fps": fps,
            "duration_s": duration_s,
            "seed": seed,
            "transparent": transparent,
            "title": params["title"],
            "subtitle": params.get("subtitle", ""),
            "backdrop": params.get("backdrop", "sky"),
            "effect": effect,
            "animation": params.get("animation", "bounce"),
            "color": params.get("color", "#ffe066"),
            "accent": params.get("accent", "#3cc8ff"),
            "outline": params.get("outline", "#141019"),
            "scale": int(params.get("scale", 2)),
            "glow": float(params.get("glow", 1.0)),
        }
    elif template == "pixel_scene":
        weather = params.get("weather", "fireflies")
        if weather != "none":
            rel = WEATHER_EFFECTS[weather]
            entries.append(rel)
            imports["fx_weather"] = rel
        raw_sprites = params.get("sprites", DEFAULT_SCENE_SPRITES)
        norm_sprites = []
        for item in raw_sprites:
            kind = item["kind"]
            rel = SCENE_SPRITES[kind]
            if rel is not None:
                entries.append(rel)
                imports[f"spr_{kind}"] = rel
            entry = {
                "kind": kind,
                "x": float(item.get("x", 0.5)),
                "y": float(item.get("y", 0.65)),
                "flip": bool(item.get("flip", False)),
                "light": float(item.get("light", 1.0)),
                "phase": float(item.get("phase", 0.0)),
            }
            if "seed" in item:
                entry["seed"] = int(item["seed"])
            if "palette" in item:
                entry["palette"] = list(item["palette"])
            norm_sprites.append(entry)
        config = {
            "width": width,
            "height": height,
            "grid_w": grid_w,
            "grid_h": grid_h,
            "fps": fps,
            "duration_s": duration_s,
            "seed": seed,
            "transparent": transparent,
            "backdrop": params.get("backdrop", "ground"),
            "weather": weather,
            "ground_y": float(params.get("ground_y", 0.78)),
            "caption": params.get("caption", ""),
            "sprites": norm_sprites,
        }
    else:  # pixel_transition
        style = params.get("style", "diamond_wipe")
        rel = TRANSITION_STYLES[style]
        entries.append(rel)
        imports["fx_trans"] = rel
        grid_w, grid_h = 320, 180
        config = {
            "width": width,
            "height": height,
            "grid_w": grid_w,
            "grid_h": grid_h,
            "fps": fps,
            "duration_s": duration_s,
            "seed": seed,
            "transparent": transparent,
            "style": style,
            "color": params.get("color", "#0b0a10"),
            "from_backdrop": params.get("from_backdrop", "sky"),
            "to_backdrop": params.get("to_backdrop", "ground"),
            "label_from": params.get("label_from", ""),
            "label_to": params.get("label_to", ""),
        }
        if "palette" in params:
            config["palette"] = list(params["palette"])

    import_map = {"imports": _collect_module_graph(entries)}
    runner_js = _render_module_js(template, imports, config).replace("</script", "<\\/script")
    bg_css = "transparent" if transparent else "#0b0a10"
    html = (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        "  <style>\n"
        f"    html, body {{ margin: 0; width: 100%; height: 100%; overflow: hidden; background: {bg_css}; }}\n"
        "    canvas { display: block; width: 100%; height: 100%; image-rendering: pixelated; }\n"
        "  </style>\n"
        f'  <script type="importmap">{_safe_json(import_map)}</script>\n'
        "</head>\n"
        "<body>\n"
        '  <canvas id="c"></canvas>\n'
        f'  <script type="module">\n{runner_js}\n  </script>\n'
        "</body>\n"
        "</html>\n"
    )
    meta = {
        "scene_pack": "pixelfx",
        "template": template,
        "seed": seed,
        "grid_width": grid_w,
        "grid_height": grid_h,
        "pixel_scale": pixel_scale,
        "transparent": transparent,
    }
    return html, meta


def build_pixelfx_scene(
    *,
    effect_template: str,
    params: dict[str, Any] | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    duration_s: float = DEFAULT_DURATION_S,
    seed: int = DEFAULT_SEED,
    pixel_scale: int | None = None,
    transparent: bool = False,
) -> SceneSpec:
    """Create a validated `SceneSpec(template='pixelfx', ...)` for `graphics.render.render_scene`."""
    scene_params: dict[str, Any] = {
        "effect_template": effect_template,
        "params": dict(params or {}),
        "seed": seed,
    }
    if pixel_scale is not None:
        scene_params["pixel_scale"] = pixel_scale
    validate_pixelfx_spec(
        {
            "template": effect_template,
            "params": scene_params["params"],
            "width": width,
            "height": height,
            "fps": fps,
            "duration_s": duration_s,
            "seed": seed,
            **({"pixel_scale": pixel_scale} if pixel_scale is not None else {}),
            "transparent": transparent,
        }
    )
    return SceneSpec(
        template="pixelfx",
        params=scene_params,
        width=width,
        height=height,
        fps=fps,
        duration_s=duration_s,
        transparent=transparent,
    )


def render_document(spec: SceneSpec) -> str:
    """Compile a `SceneSpec(template='pixelfx', ...)` into sandbox-ready HTML."""
    raw = dict(spec.params)
    compiled_spec: dict[str, Any] = {
        "template": raw.get("effect_template") or raw.get("template"),
        "params": raw.get("params") if isinstance(raw.get("params"), dict) else {},
        "width": int(spec.width),
        "height": int(spec.height),
        "fps": int(spec.fps),
        "duration_s": float(spec.duration_s),
        "transparent": bool(spec.transparent),
    }
    if "seed" in raw:
        compiled_spec["seed"] = raw["seed"]
    if "pixel_scale" in raw:
        compiled_spec["pixel_scale"] = raw["pixel_scale"]
    html, _meta = build_pixelfx_html(compiled_spec)
    return html
