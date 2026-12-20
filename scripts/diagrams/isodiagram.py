"""Isometric "development flow" diagrams in the RapidML style: 3D blocks, server towers, database cylinders,
devices, and monospace labels that run along the arrows. Pure Python -> SVG (render to PNG with rsvg-convert).

Usage: python3 isodiagram.py out_dir
"""

# ruff: noqa: E501  (SVG markup strings read better on one line)
from __future__ import annotations

import math
import sys
from pathlib import Path

COS, SIN = math.cos(math.radians(30)), math.sin(math.radians(30))
FONT = "font-family=\"'Courier New', Courier, monospace\""
INK = "#1f1f1f"


class Svg:
    def __init__(self, w: int, h: int, title: str):
        self.w, self.h = w, h
        self.parts: list[str] = [
            f'<rect width="{w}" height="{h}" fill="#ffffff"/>',
            f'<text x="{w / 2}" y="34" text-anchor="middle" {FONT} font-size="22" fill="{INK}">{esc(title)}</text>',
            '<defs><marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
            f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{INK}"/></marker></defs>',
        ]

    def add(self, s: str) -> None:
        self.parts.append(s)

    def text(self, x, y, lines, size=12, anchor="middle", rotate=0.0, color=INK):
        if isinstance(lines, str):
            lines = [lines]
        tspans = "".join(
            f'<tspan x="{x}" dy="{0 if i == 0 else size * 1.25}">{esc(line)}</tspan>' for i, line in enumerate(lines)
        )
        rot = f' transform="rotate({rotate:.2f} {x} {y})"' if rotate else ""
        self.add(
            f'<text x="{x}" y="{y}" text-anchor="{anchor}" {FONT} font-size="{size}" fill="{color}"{rot}>{tspans}</text>'
        )

    def save(self, path: Path) -> None:
        path.write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w}" height="{self.h}" viewBox="0 0 {self.w} {self.h}">'
            + "".join(self.parts)
            + "</svg>"
        )


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def iso(x: float, y: float, z: float, s: float = 1.0) -> tuple[float, float]:
    return ((x - y) * COS * s, (x + y) * SIN * s - z * s)


_BB: list | None = None  # points drawn by the icon being placed (for its bounding box)


def track(*pts):
    if _BB is not None:
        _BB.extend(pts)


def poly(pts, fill, stroke="#2b2b2b", sw=1.4):
    track(*pts)
    d = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    return f'<polygon points="{d}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}" stroke-linejoin="round"/>'


def shade(hex_color: str, f: float) -> str:
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
    r2, g2, b2 = (max(0, min(255, int(c * f))) for c in (r, g, b))
    return f"#{r2:02x}{g2:02x}{b2:02x}"


def box(svg: Svg, cx, cy, w, d, h, color, stripes=False):
    """Iso box whose bottom-front corner is near (cx, cy). Returns top-center screen point."""

    def P(x, y, z):
        sx, sy = iso(x, y, z)
        return (cx + sx, cy + sy)

    top = [P(0, 0, h), P(w, 0, h), P(w, d, h), P(0, d, h)]
    left = [P(0, d, 0), P(0, d, h), P(w, d, h), P(w, d, 0)]
    right = [P(w, 0, 0), P(w, 0, h), P(w, d, h), P(w, d, 0)]
    svg.add(poly(left, shade(color, 0.85)))
    svg.add(poly(right, shade(color, 0.68)))
    svg.add(poly(top, shade(color, 1.12)))
    if stripes:  # the "package" tape look from the reference
        for t in (0.42, 0.58):
            a, b = P(w * t, 0, h), P(w * t, d, h)
            svg.add(
                f'<line x1="{a[0]:.1f}" y1="{a[1]:.1f}" x2="{b[0]:.1f}" y2="{b[1]:.1f}" stroke="{shade(color, 1.35)}" stroke-width="5" opacity="0.8"/>'
            )
            c, e = P(w * t, d, h), P(w * t, d, h * 0.25)
            svg.add(
                f'<line x1="{c[0]:.1f}" y1="{c[1]:.1f}" x2="{e[0]:.1f}" y2="{e[1]:.1f}" stroke="{shade(color, 1.2)}" stroke-width="5" opacity="0.7"/>'
            )
    return P(w / 2, d / 2, h)


def cube(svg, x, y, size, color, label=None, label_dy=-1):
    box(svg, x - size * COS, y, size, size, size * 0.9, color, stripes=True)
    if label:
        svg.text(x - size * 0.05, y - size * 1.55 + (label_dy if label_dy != -1 else 0), label)
    return (x - size * 0.05, y - size * 0.55)


def server(svg, x, y, scale=1.0, label=None, glyph=True):
    w, d, h = 46 * scale, 120 * scale, 150 * scale
    ox = x - w * COS
    box(svg, ox, y, w, d, h, "#bdbdbd")

    # front panel details (left face)
    def P(px, py, pz):
        sx, sy = iso(px, py, pz)
        return (ox + sx, y + sy)

    for z in (0.86, 0.78, 0.30, 0.22, 0.14):
        a2 = P(0, d * 0.88, h * z)
        b2 = P(0, d * 0.55, h * z)
        svg.add(
            f'<line x1="{a2[0]:.1f}" y1="{a2[1]:.1f}" x2="{b2[0]:.1f}" y2="{b2[1]:.1f}" stroke="#ffffff" stroke-width="{5 * scale:.1f}"/>'
        )
    if glyph:  # cloud-gear mark on the right face
        c = P(w, d * 0.45, h * 0.5)
        r = 22 * scale
        svg.add(
            f'<g transform="translate({c[0]:.1f},{c[1]:.1f}) skewY(30)">'
            f'<circle cx="0" cy="0" r="{r:.1f}" fill="#0bb5f0"/><circle cx="{-r * 0.8:.1f}" cy="{r * 0.2:.1f}" r="{r * 0.7:.1f}" fill="#0bb5f0"/>'
            f'<circle cx="{r * 0.8:.1f}" cy="{r * 0.25:.1f}" r="{r * 0.65:.1f}" fill="#0bb5f0"/>'
            f'<circle cx="0" cy="0" r="{r * 0.35:.1f}" fill="none" stroke="#9adff7" stroke-width="{3 * scale:.1f}"/></g>'
        )
    if label:
        svg.text(x + 40 * scale, y - h - 30 * scale, label, anchor="start")
    return (x, y - h * 0.5)


def cylinder(svg, x, y, r=34, h=60, color="#b8bec4", label=None, bands=3):
    rx, ry = r, r * 0.42
    track((x - rx, y - h - ry), (x + rx, y + ry))
    svg.add(
        f'<path d="M{x - rx},{y - h} L{x - rx},{y} A{rx},{ry} 0 0 0 {x + rx},{y} L{x + rx},{y - h} Z" fill="{shade(color, 0.9)}" stroke="#555" stroke-width="1.2"/>'
    )
    for i in range(1, bands):
        yy = y - h * i / bands
        svg.add(
            f'<path d="M{x - rx},{yy} A{rx},{ry} 0 0 0 {x + rx},{yy}" fill="none" stroke="#ffffff" stroke-width="3"/>'
        )
    svg.add(
        f'<ellipse cx="{x}" cy="{y - h}" rx="{rx}" ry="{ry}" fill="{shade(color, 1.1)}" stroke="#555" stroke-width="1.2"/>'
    )
    if label:
        svg.text(x, y - h - ry - 14, label)
    return (x, y - h / 2)


def monitor(svg, x, y, scale=1.0, label=None, label_below=True, screen_color="#f4f6f8"):
    w, d, h = 10 * scale, 110 * scale, 90 * scale
    ox = x - w * COS
    box(svg, ox, y - 30 * scale, w, d, h, "#c9c9c9")

    def P(px, py, pz):
        sx, sy = iso(px, py, pz)
        return (ox + sx, y - 30 * scale + sy)

    scr = [P(0, d * 0.94, h * 0.92), P(0, d * 0.06, h * 0.92), P(0, d * 0.06, h * 0.10), P(0, d * 0.94, h * 0.10)]
    svg.add(poly(scr, screen_color, "#777", 1))
    box(svg, x - 8 * scale, y + 6 * scale, 26 * scale, 40 * scale, 4 * scale, "#bdbdbd")  # stand base
    box(svg, x - 70 * scale, y + 24 * scale, 22 * scale, 70 * scale, 4 * scale, "#d6d6d6")  # keyboard
    if label:
        svg.text(x, y + 75 * scale if label_below else y - 130 * scale, label)
    return (x - 10 * scale, y - 60 * scale)


def laptop(svg, x, y, scale=1.0, label=None):
    box(svg, x - 70 * scale, y, 90 * scale, 120 * scale, 6 * scale, "#c4c4c4")  # base

    def P(px, py, pz):
        sx, sy = iso(px, py, pz)
        return (x - 70 * scale + sx, y + sy)

    # screen hinged at back edge (x=90), leaning up
    s = [
        P(90 * scale, 120 * scale, 6 * scale),
        P(90 * scale, 0, 6 * scale),
        P(110 * scale, 0, 86 * scale),
        P(110 * scale, 120 * scale, 86 * scale),
    ]
    svg.add(poly(s, "#9e9e9e"))
    inner = [
        P(91 * scale, 110 * scale, 14 * scale),
        P(91 * scale, 10 * scale, 14 * scale),
        P(107 * scale, 10 * scale, 78 * scale),
        P(107 * scale, 110 * scale, 78 * scale),
    ]
    svg.add(poly(inner, "#f4f6f8", "#777", 1))
    if label:
        svg.text(x, y + 70 * scale, label)
    return (x, y - 30 * scale)


def slab(svg, x, y, w, d, h, color="#3a3a3a", screen="#e9edf0"):
    ox = x - w * COS
    box(svg, ox, y, w, d, h, color)

    def P(px, py, pz):
        sx, sy = iso(px, py, pz)
        return (ox + sx, y + sy)

    scr = [P(0, d * 0.88, h * 0.9), P(0, d * 0.12, h * 0.9), P(0, d * 0.12, h * 0.12), P(0, d * 0.88, h * 0.12)]
    svg.add(poly(scr, screen, "#666", 1))


def doc(svg, x, y, label=None):
    pts = [(x, y), (x + 34, y - 20), (x + 34, y + 38), (x, y + 58)]
    svg.add(poly(pts, "#ffffff", "#2f5f8f", 2))
    svg.add(poly([(x + 24, y - 14), (x + 34, y - 20), (x + 34, y - 4)], "#e8eef5", "#2f5f8f", 1.5))
    if label:
        svg.text(x + 17, y + 82, label)


class Node:
    def __init__(self, x0, y0, x1, y1):
        self.x0, self.y0, self.x1, self.y1 = x0, y0, x1, y1

    @property
    def c(self):
        return ((self.x0 + self.x1) / 2, (self.y0 + self.y1) / 2)


def place(svg, fn, *args, label=None, where="below", size=12, **kw):
    """Draw an icon, measure what it drew, put its label under (or over) it."""
    global _BB
    _BB = []
    fn(svg, *args, **kw)
    xs, ys = [p[0] for p in _BB], [p[1] for p in _BB]
    _BB = None
    n = Node(min(xs), min(ys), max(xs), max(ys))
    if label:
        lines = label if isinstance(label, list) else [label]
        tw = max(len(line) for line in lines) * size * 0.6
        th = len(lines) * size * 1.25
        cx = n.c[0]
        if where == "below":
            svg.text(cx, n.y1 + 22, lines, size=size)
            n.y1 += 22 + th - size * 0.6
            n.x0, n.x1 = min(n.x0, cx - tw / 2), max(n.x1, cx + tw / 2)
        elif where == "right":
            svg.text(n.x1 + 16, n.c[1] - (len(lines) - 1) * size * 0.6, lines, size=size, anchor="start")
            n.x1 += 16 + tw
    return n


def clip(n: Node, toward, pad=12):
    """Point where the ray from n's center toward `toward` leaves n's box (+pad)."""
    (cx, cy), (tx, ty) = n.c, toward
    dx, dy = tx - cx, ty - cy
    hw, hh = (n.x1 - n.x0) / 2 + pad, (n.y1 - n.y0) / 2 + pad
    t = min(hw / abs(dx) if dx else 1e9, hh / abs(dy) if dy else 1e9)
    return (cx + dx * t, cy + dy * t)


def edge(svg, a, b, label=None, side=1, size=12, gap=14, both=False, a_off=(0, 0), b_off=(0, 0)):
    ac = (a.c[0] + a_off[0], a.c[1] + a_off[1]) if isinstance(a, Node) else a
    bc = (b.c[0] + b_off[0], b.c[1] + b_off[1]) if isinstance(b, Node) else b
    p1 = clip(a, bc) if isinstance(a, Node) else a
    p2 = clip(b, ac) if isinstance(b, Node) else b
    (x1, y1), (x2, y2) = p1, p2
    m = ' marker-end="url(#arr)"' + (' marker-start="url(#arr)"' if both else "")
    svg.add(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{INK}" stroke-width="1.3"{m}/>')
    if not label:
        return
    lines = label.split("\n")
    ang = math.degrees(math.atan2(y2 - y1, x2 - x1))
    if ang > 90 or ang < -90:
        ang += 180
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2
    if abs(ang) > 62:  # near-vertical: keep text level, beside the line
        anchor = "start" if side > 0 else "end"
        svg.text(mx + (gap if side > 0 else -gap), my - (len(lines) - 1) * size * 0.6, lines, size=size, anchor=anchor)
        return
    nx, ny = -math.sin(math.radians(ang)), math.cos(math.radians(ang))
    off = gap + size * 0.8 if side > 0 else -gap - (len(lines) - 1) * size * 1.25
    svg.text(mx + nx * off, my + ny * off, lines, size=size, rotate=ang)


def phones(svg, x, y):
    slab(svg, x, y, 16, 50, 95)
    slab(svg, x + 130, y + 10, 18, 80, 130, "#2e2e2e")
    slab(svg, x + 240, y - 110, 12, 120, 90, "#cfcfcf", "#f4f6f8")


# ---------------------------------------------------------------------------------------------------------------
def production_flow(out: Path):
    s = Svg(2000, 1450, "AIVIDIO production flow")
    agent = place(s, monitor, 230, 430, 0.95, label=["AI agents (MCP / API)", "Claude, Codex, your own bots"])
    you = place(s, laptop, 240, 900, 1.0, label=["You: studio.aividio.com", "browser, CLI or a pasted URL"])
    api = place(s, cube, 640, 720, 96, "#3a78c2", label="AIVIDIO API")
    director = place(s, cube, 1000, 440, 84, "#7bd63a", label="Agentic Director (Opus 5.5)")
    p1 = place(s, cube, 1500, 210, 56, "#7bd63a", label="Higgsfield / fal / Gemini", where="right")
    p2 = place(s, cube, 1560, 420, 50, "#7bd63a", label="Fish TTS voices", where="right")
    p3 = place(s, cube, 1500, 620, 50, "#7bd63a", label="Colab GPU (owner)", where="right")
    s.text(1560, 90, ["Generation providers: every paid call", "is reserved in the budget ledger"], size=13)
    srv = place(s, server, 1060, 1000, 1.0, label=["Render workers", "FFmpeg, Chromium, native animation"])
    db = place(s, cylinder, 470, 1200, 46, 80, label="Postgres + Redis")
    st = place(s, cylinder, 760, 1230, 40, 60, label=["Object storage", "(MP4, captions)"])
    fin = place(s, doc, 1420, 1080, label=["Final MP4 + captions", "+ thumbnail"])
    dev = place(
        s,
        phones,
        1640,
        1110,
        label=["Published to YouTube, TikTok, Instagram,", "X and LinkedIn: watched on any device"],
    )

    edge(s, agent, api, "Same API, MCP tools,\nJSON output", side=1)
    edge(s, you, api, "Brief, style URL or\nuploaded footage", side=-1)
    edge(s, api, director, "Plan, storyboard,\nscene tasks", side=-1)
    edge(s, director, p1, "Images, video clips", side=-1)
    edge(s, director, p2, "Narration", side=-1)
    edge(s, director, p3, "Heavy GPU jobs", side=1)
    edge(s, director, srv, "Edit + render;\nvision critic\nredoes weak scenes", side=1)
    edge(s, api, db, "Jobs, quotas, ledger", side=-1)
    edge(s, srv, st, "Outputs", side=1)
    edge(s, srv, fin, "Human approval gate", side=-1)
    edge(s, fin, dev, "Publish", side=-1)
    s.text(
        1000,
        1420,
        "Every capability is reachable by API, CLI and MCP with the same tenant isolation and spend caps.",
        size=13,
    )
    s.save(out / "aividio-production-flow.svg")


def purchase_flow(out: Path):
    s = Svg(1900, 900, "AIVIDIO purchase and first-run flow")
    v = place(s, laptop, 200, 480, 1.0, label=["Visitor on", "aividio.com/pricing"])
    land = place(s, cube, 520, 240, 72, "#3a78c2", label=["Landing page:", "one CTA, live price"])
    polar = place(s, server, 900, 520, 0.9, label=["Polar checkout", "(merchant of record)"])
    hook = place(s, cube, 1260, 240, 66, "#7bd63a", label=["Webhook:", "verified, idempotent"])
    db = place(s, cylinder, 1180, 760, 44, 70, label="Tenant + plan + quotas")
    mail = place(s, doc, 1520, 470, label="Magic sign-in link")
    studio = place(s, monitor, 1760, 230, 1.0, label=["/welcome guided first run:", "describe -> style -> render"])
    edge(s, v, land, "Clicks 'Get AIVIDIO'", side=-1)
    edge(s, land, polar, "One-page checkout:\nemail -> card -> pay", side=-1)
    edge(s, polar, hook, "order.paid /\nsubscription events", side=1)
    edge(s, hook, db, "Provision access", side=1)
    edge(s, hook, mail, "Send link", side=-1)
    edge(s, mail, studio, "No password, ever", side=1)
    s.text(
        950,
        870,
        "Prices come from Polar's product API (never hard-coded). Sandbox until the owner approves live mode.",
        size=13,
    )
    s.save(out / "aividio-purchase-flow.svg")


def agentic_loop(out: Path):
    s = Svg(1900, 1200, "AIVIDIO Agentic Director loop")
    brief = place(s, doc, 120, 540, label="Brief + channel style")
    d = place(s, cube, 520, 580, 90, "#3a78c2", label="Director (Opus 5.5)")
    plan = place(s, cube, 820, 300, 60, "#7bd63a", label="Research + beat sheet")
    gen = place(s, cube, 1160, 300, 60, "#7bd63a", label="Generate scenes")
    code = place(s, cube, 1000, 820, 60, "#7bd63a", label="Motion-graphics code")
    rnd = place(s, server, 1560, 760, 0.85, label=["Render", "(16:9 or 9:16)"])
    critic = place(s, monitor, 1640, 300, 0.95, label=["Vision critic: frames", "+ contact sheet"])
    you = place(s, laptop, 720, 1020, 0.95, label="You approve before publish")
    edge(s, brief, d, "Prompt", side=-1)
    edge(s, d, plan, "1. Plan its own tasks", side=-1)
    edge(s, plan, gen, "2. Storyboard", side=-1)
    edge(s, d, code, "3. Write scene code\n(sandboxed)", side=1)
    edge(s, gen, rnd, "4. Assemble", side=-1)
    edge(s, code, rnd, "", side=1)
    edge(s, rnd, critic, "5. Review pixels", side=1, a_off=(30, 0), b_off=(30, 0))
    edge(s, critic, gen)
    s.text((gen.x1 + critic.x0) / 2, gen.c[1] - 34, ["6. Weak scene?", "Redo it (capped)"])
    edge(s, rnd, you, "7. Passing cut only", side=1)
    s.save(out / "aividio-agentic-director-loop.svg")


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    out.mkdir(parents=True, exist_ok=True)
    production_flow(out)
    purchase_flow(out)
    agentic_loop(out)
    print("wrote", *sorted(p.name for p in out.glob("*.svg")))
