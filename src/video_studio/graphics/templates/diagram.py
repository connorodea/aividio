"""Animated diagram motion-graphics scene pack (`template="diagram"`, VS-10-009).

Provides five declarative animated diagram kinds:
  - ``flowchart``     connected process nodes with progressive node pop-in and animated arrows
  - ``timeline``      vertical/horizontal milestone timeline with glowing spine and animated pulses
  - ``comparison``    two-column A-vs-B / Before-vs-After animated comparison cards
  - ``funnel``        tapered conversion/pipeline stages with proportional animated widths
  - ``architecture``  layered system tiers with animated vertical data-flow connectors

Compiles to both:
  1. A sandbox-safe HTML5 Canvas/JS document (`window.__vsSeek`) for `video_studio.graphics.render`.
  2. Deterministic Pillow RGB frames for our native Pillow + FFmpeg renderer (bundled `DejaVuSans-Bold.ttf`).
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from video_studio.graphics.scene import MAX_DURATION_S, MAX_FPS, MAX_HEIGHT, MAX_WIDTH, SceneSpec
from video_studio.render import FONT_PATH

DIAGRAM_KINDS: tuple[str, ...] = ("flowchart", "timeline", "comparison", "funnel", "architecture")

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30
DEFAULT_DURATION_S = 5.0

MAX_TITLE_CHARS = 140
MAX_NODES = 8
MAX_EDGES = 12
MAX_LABEL_CHARS = 80
MAX_SUBLABEL_CHARS = 120
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_PALETTE_KEYS = frozenset({"bg", "surface", "fg", "accent", "accent2", "muted"})
_ALLOWED_PARAM_KEYS = frozenset(
    {
        "kind",
        "title",
        "subtitle",
        "nodes",
        "edges",
        "left_title",
        "right_title",
        "left_items",
        "right_items",
        "palette",
    }
)

DEFAULT_PALETTE: dict[str, str] = {
    "bg": "#090F1E",
    "surface": "#142038",
    "fg": "#F8FAFC",
    "accent": "#22D3EE",
    "accent2": "#F472B6",
    "muted": "#94A3B8",
}

_KIND_METADATA: tuple[dict[str, Any], ...] = (
    {
        "id": "flowchart",
        "summary": "Animated process flowchart with sequential node reveals and directional arrows.",
        "required": ["title", "nodes"],
    },
    {
        "id": "timeline",
        "summary": "Animated milestone timeline with glowing progress spine and timestamp tags.",
        "required": ["title", "nodes"],
    },
    {
        "id": "comparison",
        "summary": "Side-by-side or stacked A-vs-B comparison cards with animated item reveals.",
        "required": ["title", "left_items", "right_items"],
    },
    {
        "id": "funnel",
        "summary": "Tapered pipeline/conversion funnel with proportional animated stage bars.",
        "required": ["title", "nodes"],
    },
    {
        "id": "architecture",
        "summary": "Layered system architecture diagram with animated tier connectors.",
        "required": ["title", "nodes"],
    },
)


def list_diagram_kinds() -> list[dict[str, Any]]:
    """Return catalog metadata for every built-in animated diagram kind."""
    return [
        {
            **item,
            "template": "diagram",
            "default_palette": dict(DEFAULT_PALETTE),
            "license": "first-party (Video Studio)",
        }
        for item in _KIND_METADATA
    ]


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _ease_out(u: float) -> float:
    t = _clamp(u)
    return 1.0 - ((1.0 - t) ** 3)


def _seg(t: float, a: float, b: float) -> float:
    if b <= a:
        return 1.0 if t >= b else 0.0
    return _clamp((t - a) / (b - a))


def _hex_rgb(code: str) -> tuple[int, int, int]:
    h = code.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _blend(bg: tuple[int, int, int], fg: tuple[int, int, int], alpha: float) -> tuple[int, int, int]:
    a = _clamp(alpha)
    return (
        int(round(bg[0] + (fg[0] - bg[0]) * a)),
        int(round(bg[1] + (fg[1] - bg[1]) * a)),
        int(round(bg[2] + (fg[2] - bg[2]) * a)),
    )


def _resolve_palette(raw: Any) -> dict[str, str]:
    pal = dict(DEFAULT_PALETTE)
    if raw is None:
        return pal
    if not isinstance(raw, dict):
        raise ValueError("palette must be an object mapping palette keys to #RRGGBB hex colors")
    unknown = sorted(set(raw) - _PALETTE_KEYS)
    if unknown:
        raise ValueError(f"unknown palette keys: {', '.join(unknown)}")
    for key, val in raw.items():
        if not isinstance(val, str) or not _HEX_COLOR_RE.fullmatch(val):
            raise ValueError(f"palette.{key} must be a #RRGGBB hex color")
        pal[key] = val.upper()
    return pal


def validate_diagram_params(params: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize params for `template="diagram"`."""
    if not isinstance(params, dict):
        raise ValueError("params must be a JSON object")
    unknown = sorted(set(params) - _ALLOWED_PARAM_KEYS)
    if unknown:
        raise ValueError(f"unknown diagram params: {', '.join(unknown)}")

    kind = params.get("kind", "flowchart")
    if not isinstance(kind, str) or kind not in DIAGRAM_KINDS:
        raise ValueError(f"kind must be one of {', '.join(DIAGRAM_KINDS)}")

    title = params.get("title", "")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be a non-empty string")
    title = title.strip()
    if len(title) > MAX_TITLE_CHARS:
        raise ValueError(f"title exceeds {MAX_TITLE_CHARS} characters")

    subtitle_raw = params.get("subtitle", "") or ""
    if not isinstance(subtitle_raw, str):
        raise ValueError("subtitle must be a string")
    subtitle = subtitle_raw.strip()[:200]

    nodes_raw = params.get("nodes") or []
    if not isinstance(nodes_raw, list) or len(nodes_raw) > MAX_NODES:
        raise ValueError(f"nodes must be a list of at most {MAX_NODES} items")

    nodes: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(nodes_raw):
        if isinstance(item, str):
            label = item.strip()
            if not label:
                raise ValueError(f"nodes[{idx}] must not be blank")
            nid = f"n{idx + 1}"
            nodes.append(
                {
                    "id": nid,
                    "label": label[:MAX_LABEL_CHARS],
                    "sublabel": "",
                    "tag": "",
                    "value": None,
                    "highlight": False,
                }
            )
            seen_ids.add(nid)
            continue
        if not isinstance(item, dict):
            raise ValueError(f"nodes[{idx}] must be an object or string")
        nid = str(item.get("id") or f"n{idx + 1}")
        if not _ID_RE.fullmatch(nid):
            raise ValueError(f"nodes[{idx}].id is invalid")
        if nid in seen_ids:
            raise ValueError(f"duplicate node id {nid!r}")
        seen_ids.add(nid)
        label = item.get("label", "")
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"nodes[{idx}].label must be a non-empty string")
        sublabel = str(item.get("sublabel") or "").strip()[:MAX_SUBLABEL_CHARS]
        tag = str(item.get("tag") or "").strip()[:24]
        val_raw = item.get("value")
        val: float | None = None
        if val_raw is not None:
            if isinstance(val_raw, bool) or not isinstance(val_raw, (int, float)) or not math.isfinite(float(val_raw)):
                raise ValueError(f"nodes[{idx}].value must be a finite number")
            if float(val_raw) < 0:
                raise ValueError(f"nodes[{idx}].value must be non-negative")
            val = float(val_raw)
        highlight = bool(item.get("highlight", False))
        nodes.append(
            {
                "id": nid,
                "label": label.strip()[:MAX_LABEL_CHARS],
                "sublabel": sublabel,
                "tag": tag,
                "value": val,
                "highlight": highlight,
            }
        )

    edges_raw = params.get("edges") or []
    if not isinstance(edges_raw, list) or len(edges_raw) > MAX_EDGES:
        raise ValueError(f"edges must be a list of at most {MAX_EDGES} items")
    edges: list[dict[str, str]] = []
    for idx, edge in enumerate(edges_raw):
        if not isinstance(edge, dict):
            raise ValueError(f"edges[{idx}] must be an object")
        src = str(edge.get("from_id") or edge.get("from") or "")
        dst = str(edge.get("to_id") or edge.get("to") or "")
        if src not in seen_ids or dst not in seen_ids:
            raise ValueError(f"edges[{idx}] references an unknown node id")
        if src == dst:
            raise ValueError(f"edges[{idx}] cannot connect a node to itself")
        edges.append({"from_id": src, "to_id": dst, "label": str(edge.get("label") or "").strip()[:40]})

    left_title = str(params.get("left_title") or "Option A").strip()[:60]
    right_title = str(params.get("right_title") or "Option B").strip()[:60]
    left_raw = params.get("left_items") or []
    right_raw = params.get("right_items") or []
    if not isinstance(left_raw, list) or not isinstance(right_raw, list):
        raise ValueError("left_items and right_items must be lists of strings")
    left_items = [str(x).strip()[:MAX_LABEL_CHARS] for x in left_raw[:6] if str(x).strip()]
    right_items = [str(x).strip()[:MAX_LABEL_CHARS] for x in right_raw[:6] if str(x).strip()]

    if kind == "comparison":
        if not left_items or not right_items:
            raise ValueError("comparison diagram requires non-empty left_items and right_items")
    else:
        if len(nodes) < 2:
            raise ValueError(f"{kind} diagram requires at least 2 nodes")
        if kind == "flowchart" and not edges:
            edges = [
                {"from_id": nodes[i]["id"], "to_id": nodes[i + 1]["id"], "label": ""} for i in range(len(nodes) - 1)
            ]

    palette = _resolve_palette(params.get("palette"))
    return {
        "kind": kind,
        "title": title,
        "subtitle": subtitle,
        "nodes": nodes,
        "edges": edges,
        "left_title": left_title,
        "right_title": right_title,
        "left_items": left_items,
        "right_items": right_items,
        "palette": palette,
    }


def build_diagram_scene(
    *,
    kind: str = "flowchart",
    title: str,
    subtitle: str = "",
    nodes: list[dict[str, Any] | str] | None = None,
    edges: list[dict[str, str]] | None = None,
    left_title: str = "Before",
    right_title: str = "After",
    left_items: list[str] | None = None,
    right_items: list[str] | None = None,
    palette: dict[str, str] | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    duration_s: float = DEFAULT_DURATION_S,
) -> SceneSpec:
    """Build a validated `SceneSpec` for `template="diagram"`."""
    raw: dict[str, Any] = {
        "kind": kind,
        "title": title,
        "subtitle": subtitle,
        "nodes": nodes or [],
        "edges": edges or [],
        "left_title": left_title,
        "right_title": right_title,
        "left_items": left_items or [],
        "right_items": right_items or [],
    }
    if palette is not None:
        raw["palette"] = palette
    validated = validate_diagram_params(raw)
    if not (2 <= width <= MAX_WIDTH and 2 <= height <= MAX_HEIGHT):
        raise ValueError("dimensions out of range")
    if not (1 <= fps <= MAX_FPS and 0 < duration_s <= MAX_DURATION_S):
        raise ValueError("fps or duration_s out of range")
    return SceneSpec(
        template="diagram",
        params=validated,
        width=width,
        height=height,
        fps=fps,
        duration_s=duration_s,
    )


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    clamped = max(12, min(200, int(size)))
    try:
        return ImageFont.truetype(str(FONT_PATH), clamped)
    except OSError:
        return ImageFont.load_default()


def _draw_arrow(
    draw: ImageDraw.ImageDraw,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    progress: float,
    color: tuple[int, int, int],
    width_px: int,
) -> None:
    p = _clamp(progress)
    if p <= 0.01:
        return
    cx = x0 + (x1 - x0) * p
    cy = y0 + (y1 - y0) * p
    draw.line([(x0, y0), (cx, cy)], fill=color, width=width_px)
    if p > 0.2:
        angle = math.atan2(y1 - y0, x1 - x0)
        head = max(10.0, width_px * 3.2)
        left = (cx - head * math.cos(angle - 0.5), cy - head * math.sin(angle - 0.5))
        right = (cx - head * math.cos(angle + 0.5), cy - head * math.sin(angle + 0.5))
        draw.polygon([(cx, cy), left, right], fill=color)


def render_diagram_frame(
    params: dict[str, Any],
    width: int,
    height: int,
    t_s: float,
    duration_s: float,
) -> Image.Image:
    """Render one deterministic animated RGB frame of a `diagram` scene using Pillow."""
    p = validate_diagram_params(params)
    pal = {k: _hex_rgb(v) for k, v in p["palette"].items()}
    norm_t = _clamp(t_s / max(duration_s, 1e-6))

    img = Image.new("RGB", (width, height), pal["bg"])
    draw = ImageDraw.Draw(img)

    # Subtle blueprint dot grid
    grid_step = max(36, min(width, height) // 18)
    grid_col = _blend(pal["bg"], pal["surface"], 0.65)
    for gx in range(grid_step, width, grid_step):
        for gy in range(grid_step, height, grid_step):
            draw.rectangle([gx - 1, gy - 1, gx + 1, gy + 1], fill=grid_col)

    base = min(width, height)
    pad_x = int(width * 0.08)
    title_y = int(height * 0.06)

    # Header title + subtitle
    k_hdr = _ease_out(_seg(norm_t, 0.0, 0.18))
    t_font = _load_font(base * 0.056)
    s_font = _load_font(base * 0.032)
    draw.text(
        (pad_x, title_y + int((1.0 - k_hdr) * 24)), p["title"], font=t_font, fill=_blend(pal["bg"], pal["fg"], k_hdr)
    )
    body_top = title_y + int(base * 0.085)
    if p["subtitle"]:
        draw.text((pad_x, body_top), p["subtitle"], font=s_font, fill=_blend(pal["bg"], pal["muted"], k_hdr))
        body_top += int(base * 0.055)
    body_top += int(height * 0.025)
    body_bottom = int(height * 0.92)
    body_h = max(120, body_bottom - body_top)

    kind = p["kind"]
    nodes = p["nodes"]

    if kind == "flowchart":
        n = len(nodes)
        portrait = height >= width
        l_font = _load_font(base * 0.036)
        sub_font = _load_font(base * 0.025)
        centers: dict[str, tuple[int, int, int, int]] = {}  # id -> (x0, y0, x1, y1)

        if portrait:
            gap = max(28, int(body_h * 0.05))
            box_h = max(64, min(int(height * 0.14), (body_h - gap * (n - 1)) // n))
            box_w = width - 2 * pad_x
            total_h = n * box_h + (n - 1) * gap
            start_y = body_top + max(0, (body_h - total_h) // 2)
            for idx, node in enumerate(nodes):
                y0 = start_y + idx * (box_h + gap)
                centers[node["id"]] = (pad_x, y0, pad_x + box_w, y0 + box_h)
        else:
            gap = max(28, int((width - 2 * pad_x) * 0.04))
            box_w = max(120, (width - 2 * pad_x - gap * (n - 1)) // n)
            box_h = min(int(body_h * 0.48), 220)
            y0 = body_top + (body_h - box_h) // 2
            for idx, node in enumerate(nodes):
                x0 = pad_x + idx * (box_w + gap)
                centers[node["id"]] = (x0, y0, x0 + box_w, y0 + box_h)

        # Draw animated edges first
        for e_idx, edge in enumerate(p["edges"]):
            eu = 0.22 + (e_idx / max(len(p["edges"]), 1)) * 0.55
            ek = _ease_out(_seg(norm_t, eu, min(0.96, eu + 0.16)))
            sx0, sy0, sx1, sy1 = centers[edge["from_id"]]
            dx0, dy0, dx1, dy1 = centers[edge["to_id"]]
            if portrait:
                _draw_arrow(
                    draw,
                    (sx0 + sx1) / 2,
                    sy1 + 4,
                    (dx0 + dx1) / 2,
                    dy0 - 4,
                    ek,
                    pal["accent"],
                    max(3, base // 240),
                )
            else:
                _draw_arrow(
                    draw,
                    sx1 + 4,
                    (sy0 + sy1) / 2,
                    dx0 - 4,
                    (dy0 + dy1) / 2,
                    ek,
                    pal["accent"],
                    max(3, base // 240),
                )

        # Draw animated nodes
        for idx, node in enumerate(nodes):
            nu = 0.08 + (idx / max(n, 1)) * 0.62
            nk = _ease_out(_seg(norm_t, nu, min(0.92, nu + 0.18)))
            x0, y0, x1, y1 = centers[node["id"]]
            inset = int((1.0 - nk) * 18)
            outline_col = pal["accent2"] if node["highlight"] else pal["accent"]
            draw.rounded_rectangle(
                [x0 + inset, y0 + inset, x1 - inset, y1 - inset],
                radius=max(12, int(base * 0.02)),
                fill=_blend(pal["bg"], pal["surface"], nk),
                outline=_blend(pal["bg"], outline_col, nk),
                width=max(3, base // 300),
            )
            badge = f"{idx + 1}"
            draw.text(
                (x0 + 22 + inset, y0 + 18 + inset),
                f"{badge}. {node['label']}",
                font=l_font,
                fill=_blend(pal["bg"], pal["fg"], nk),
            )
            if node["sublabel"]:
                draw.text(
                    (x0 + 22 + inset, y0 + int((y1 - y0) * 0.56) + inset),
                    node["sublabel"],
                    font=sub_font,
                    fill=_blend(pal["bg"], pal["muted"], nk),
                )

    elif kind == "timeline":
        n = len(nodes)
        spine_x = pad_x + int(width * 0.08)
        top_y = body_top + 24
        bot_y = body_bottom - 24
        k_spine = _ease_out(_seg(norm_t, 0.05, 0.85))
        draw.line([(spine_x, top_y), (spine_x, bot_y)], fill=pal["surface"], width=max(4, base // 200))
        draw.line(
            [(spine_x, top_y), (spine_x, top_y + int((bot_y - top_y) * k_spine))],
            fill=pal["accent"],
            width=max(5, base // 180),
        )
        l_font = _load_font(base * 0.038)
        s_font = _load_font(base * 0.026)
        step_y = (bot_y - top_y) // max(1, n - 1)
        for idx, node in enumerate(nodes):
            nu = 0.10 + (idx / max(n, 1)) * 0.68
            nk = _ease_out(_seg(norm_t, nu, min(0.95, nu + 0.16)))
            cy = top_y + idx * step_y
            rad = max(12, int(base * 0.018 * max(0.3, nk)))
            dot_col = pal["accent2"] if node["highlight"] else pal["accent"]
            draw.ellipse([spine_x - rad, cy - rad, spine_x + rad, cy + rad], fill=_blend(pal["bg"], dot_col, nk))
            card_x0 = spine_x + int(width * 0.06) + int((1.0 - nk) * 60)
            card_x1 = width - pad_x + int((1.0 - nk) * 60)
            card_h = max(72, min(140, step_y - 24))
            cy0 = max(body_top, cy - card_h // 2)
            draw.rounded_rectangle(
                [card_x0, cy0, card_x1, cy0 + card_h],
                radius=14,
                fill=_blend(pal["bg"], pal["surface"], nk),
                outline=_blend(pal["bg"], dot_col, 0.7 * nk),
                width=2,
            )
            prefix = f"[{node['tag']}] " if node["tag"] else ""
            draw.text(
                (card_x0 + 20, cy0 + 14), f"{prefix}{node['label']}", font=l_font, fill=_blend(pal["bg"], pal["fg"], nk)
            )
            if node["sublabel"]:
                draw.text(
                    (card_x0 + 20, cy0 + int(card_h * 0.56)),
                    node["sublabel"],
                    font=s_font,
                    fill=_blend(pal["bg"], pal["muted"], nk),
                )

    elif kind == "comparison":
        gap = max(20, int(base * 0.03))
        portrait = height >= width
        h_font = _load_font(base * 0.044)
        i_font = _load_font(base * 0.032)

        cols = [
            (p["left_title"], p["left_items"], pal["muted"], 0.10),
            (p["right_title"], p["right_items"], pal["accent"], 0.28),
        ]
        for c_idx, (col_title, items, col_accent, start_u) in enumerate(cols):
            ck = _ease_out(_seg(norm_t, start_u, start_u + 0.24))
            if portrait:
                ch = (body_h - gap) // 2
                x0, y0 = pad_x, body_top + c_idx * (ch + gap) + int((1.0 - ck) * 40)
                x1, y1 = width - pad_x, y0 + ch
            else:
                cw = (width - 2 * pad_x - gap) // 2
                x0, y0 = pad_x + c_idx * (cw + gap), body_top + int((1.0 - ck) * 40)
                x1, y1 = x0 + cw, body_bottom
            draw.rounded_rectangle(
                [x0, y0, x1, y1],
                radius=18,
                fill=_blend(pal["bg"], pal["surface"], ck),
                outline=_blend(pal["bg"], col_accent, ck),
                width=3,
            )
            draw.text((x0 + 28, y0 + 24), col_title, font=h_font, fill=_blend(pal["bg"], col_accent, ck))
            draw.line([(x0 + 28, y0 + int(base * 0.085)), (x1 - 28, y0 + int(base * 0.085))], fill=col_accent, width=2)
            iy = y0 + int(base * 0.11)
            row_step = max(42, (y1 - iy - 20) // max(1, len(items)))
            for r_idx, text in enumerate(items):
                rk = _ease_out(_seg(norm_t, start_u + 0.12 + r_idx * 0.08, min(0.95, start_u + 0.30 + r_idx * 0.08)))
                marker = "✓" if c_idx == 1 else "•"
                draw.text(
                    (x0 + 28 + int((1.0 - rk) * 35), iy + r_idx * row_step),
                    f"{marker} {text}",
                    font=i_font,
                    fill=_blend(pal["bg"], pal["fg"], rk),
                )

    elif kind == "funnel":
        n = len(nodes)
        gap = max(16, int(body_h * 0.03))
        stage_h = max(64, (body_h - gap * (n - 1)) // n)
        max_w = width - 2 * pad_x
        l_font = _load_font(base * 0.036)
        max_val = max((nd["value"] for nd in nodes if nd["value"] is not None), default=None)
        for idx, node in enumerate(nodes):
            nu = 0.08 + (idx / max(n, 1)) * 0.62
            nk = _ease_out(_seg(norm_t, nu, min(0.95, nu + 0.20)))
            if max_val and max_val > 0 and node["value"] is not None:
                ratio = max(0.32, node["value"] / max_val)
            else:
                ratio = max(0.35, 1.0 - (idx * 0.55 / max(1, n - 1)))
            bar_w = int(max_w * ratio * nk)
            cx = width // 2
            y0 = body_top + idx * (stage_h + gap)
            x0, x1 = cx - bar_w // 2, cx + bar_w // 2
            stage_col = _blend(pal["accent"], pal["accent2"], idx / max(1, n - 1))
            if x1 > x0 + 6:
                draw.rounded_rectangle(
                    [x0, y0, x1, y0 + stage_h], radius=14, fill=_blend(pal["bg"], stage_col, 0.85 * nk)
                )
            val_suffix = f" ({int(node['value']):,})" if node["value"] is not None else ""
            txt = f"{node['label']}{val_suffix}"
            tb = draw.textbbox((0, 0), txt, font=l_font)
            draw.text(
                (cx - (tb[2] - tb[0]) // 2, y0 + (stage_h - (tb[3] - tb[1])) // 2),
                txt,
                font=l_font,
                fill=_blend(pal["bg"], pal["bg"] if nk > 0.4 else pal["fg"], nk),
            )

    else:  # architecture
        n = len(nodes)
        gap = max(24, int(body_h * 0.05))
        tier_h = max(72, (body_h - gap * (n - 1)) // n)
        l_font = _load_font(base * 0.038)
        s_font = _load_font(base * 0.026)
        for idx, node in enumerate(nodes):
            nu = 0.08 + (idx / max(n, 1)) * 0.60
            nk = _ease_out(_seg(norm_t, nu, min(0.94, nu + 0.20)))
            y0 = body_top + idx * (tier_h + gap) + int((1.0 - nk) * 28)
            y1 = y0 + tier_h
            col = pal["accent2"] if node["highlight"] else pal["accent"]
            draw.rounded_rectangle(
                [pad_x, y0, width - pad_x, y1],
                radius=16,
                fill=_blend(pal["bg"], pal["surface"], nk),
                outline=_blend(pal["bg"], col, nk),
                width=3,
            )
            tag_w = max(84, int(width * 0.14))
            draw.rounded_rectangle(
                [pad_x + 16, y0 + 16, pad_x + 16 + tag_w, y1 - 16], radius=10, fill=_blend(pal["bg"], col, 0.25 * nk)
            )
            draw.text(
                (pad_x + 30, y0 + (tier_h // 2) - 14),
                node["tag"] or f"L{idx + 1}",
                font=s_font,
                fill=_blend(pal["bg"], col, nk),
            )
            draw.text((pad_x + tag_w + 36, y0 + 18), node["label"], font=l_font, fill=_blend(pal["bg"], pal["fg"], nk))
            if node["sublabel"]:
                draw.text(
                    (pad_x + tag_w + 36, y0 + int(tier_h * 0.56)),
                    node["sublabel"],
                    font=s_font,
                    fill=_blend(pal["bg"], pal["muted"], nk),
                )
            if idx < n - 1:
                ek = _ease_out(_seg(norm_t, nu + 0.10, min(0.96, nu + 0.26)))
                _draw_arrow(draw, width / 2, y1 + 2, width / 2, y1 + gap - 2, ek, pal["accent"], max(3, base // 260))

    return img


def render_document(spec: SceneSpec) -> str:
    """Compile a sandbox-safe HTML5 Canvas/JS document for headless-Chromium `graphics.render`."""
    p = validate_diagram_params(dict(spec.params))
    payload_json = json.dumps(
        {**p, "width": spec.width, "height": spec.height, "duration_s": spec.duration_s},
        ensure_ascii=False,
        sort_keys=True,
    ).replace("<", "\\u003c")

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <style>
    html, body {{ margin: 0; padding: 0; width: 100%; height: 100%; overflow: hidden;
      background: {p["palette"]["bg"]}; }}
    canvas {{ display: block; width: 100vw; height: 100vh; }}
  </style>
</head>
<body>
  <canvas id="stage" width="{spec.width}" height="{spec.height}"></canvas>
  <script id="diagram-data" type="application/json">{payload_json}</script>
  <script>
    (function () {{
      const cfg = JSON.parse(document.getElementById("diagram-data").textContent);
      const canvas = document.getElementById("stage");
      const g = canvas.getContext("2d");
      const W = cfg.width, H = cfg.height, D = Math.max(0.001, cfg.duration_s);
      const pal = cfg.palette;
      const clamp = (x, a = 0, b = 1) => Math.max(a, Math.min(b, x));
      const seg = (t, a, b) => (b <= a ? (t >= b ? 1 : 0) : clamp((t - a) / (b - a)));
      const eo = (t) => 1 - Math.pow(1 - clamp(t), 3);
      window.__vsSeek = (t) => {{
        const u = clamp(t / D);
        const base = Math.min(W, H), padX = W * 0.08;
        g.fillStyle = pal.bg;
        g.fillRect(0, 0, W, H);
        g.fillStyle = pal.fg;
        g.font = `800 ${{Math.round(base * 0.056)}}px system-ui, sans-serif`;
        g.textBaseline = "top";
        g.fillText(cfg.title, padX, H * 0.06);
        const nodes = cfg.nodes || [];
        const n = Math.max(1, nodes.length);
        const topY = H * 0.18, availH = H * 0.74;
        const gap = Math.max(20, availH * 0.05);
        const boxH = Math.max(64, (availH - gap * (n - 1)) / n);
        nodes.forEach((nd, i) => {{
          const k = eo(seg(u, 0.08 + (i / n) * 0.62, Math.min(0.95, 0.26 + (i / n) * 0.62)));
          const y0 = topY + i * (boxH + gap);
          g.globalAlpha = k;
          g.fillStyle = pal.surface;
          g.strokeStyle = nd.highlight ? pal.accent2 : pal.accent;
          g.lineWidth = 3;
          g.beginPath();
          g.roundRect(padX, y0, W - padX * 2, boxH, 14);
          g.fill();
          g.stroke();
          g.fillStyle = pal.fg;
          g.font = `700 ${{Math.round(base * 0.036)}}px system-ui, sans-serif`;
          g.fillText(`${{i + 1}}. ${{nd.label}}`, padX + 24, y0 + 18);
          g.globalAlpha = 1;
        }});
      }};
      window.__vsSeek(0);
    }})();
  </script>
</body>
</html>
"""
