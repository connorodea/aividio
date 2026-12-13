"""MIT-adapted Canvas 2D template renderers (part 1 of 2: styles 1-6).

Adapted from MIT-licensed demo code in lemomo-ai/lemo-opuscar (Copyright (c) 2026 Lemomo / LemoLab):
- core/lib.js
- styles/ascii-crt/demo/crt.js, term.js
- styles/blueprint/demo/draw.js, paper.js
- styles/swiss-motion/demo/ease.js, film.js
- styles/bauhaus-shapes/demo/film.js
- styles/dark-keynote/demo/engine.js
- styles/hologram-hud/demo/engine/hud.js

No Markdown docs, prompts, fonts, audio, Clawd assets, or third-party media are included.
"""

from __future__ import annotations

STYLES_PART1: dict[str, dict[str, object]] = {
    "ascii-crt": {
        "summary": "Amber phosphor CRT terminal with curved bezel, scanlines, bloom glow, and typed readout lines.",
        "palette": {
            "bg": "#090704",
            "surface": "#151008",
            "fg": "#ffb000",
            "accent": "#ffe6a3",
            "accent2": "#7ec8ff",
            "muted": "#8a5608",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const pad = Math.round(U * 0.065);
  const rx = pad, ry = pad, rw = W - pad * 2, rh = H - pad * 2;
  const rad = Math.round(U * 0.045);

  // Outer plastic bezel
  g.fillStyle = P.bg;
  g.fillRect(0, 0, W, H);

  // Subtle glow cast onto bezel from screen
  const bGlow = g.createRadialGradient(W * 0.5, H * 0.5, U * 0.15, W * 0.5, H * 0.5, Math.max(W, H) * 0.65);
  bGlow.addColorStop(0, rgba(P.fg, 0.22));
  bGlow.addColorStop(1, rgba(P.bg, 0));
  g.fillStyle = bGlow;
  g.fillRect(0, 0, W, H);

  // Curved screen clipping region
  g.save();
  rr(g, rx, ry, rw, rh, rad);
  g.fillStyle = P.surface;
  g.fill();
  g.clip();

  // Phosphor glass ambient gradient
  const glass = g.createRadialGradient(W * 0.45, H * 0.42, 0, W * 0.5, H * 0.5, Math.max(rw, rh) * 0.72);
  glass.addColorStop(0, mix(P.surface, P.fg, 0.14));
  glass.addColorStop(1, P.bg);
  g.fillStyle = glass;
  g.fillRect(rx, ry, rw, rh);

  // Power-on horizontal beam settle in first 0.22s (never fully black at t=0)
  const power = 0.35 + 0.65 * eo(seg(t, 0, Math.min(0.35, DUR * 0.18)));
  const flick = 0.97 + 0.03 * Math.sin(t * 53.0);

  // Inner ASCII terminal frame
  const bx = rx + Math.round(U * 0.055);
  const by = ry + Math.round(U * 0.055);
  const bw = rw - Math.round(U * 0.11);
  const bh = rh - Math.round(U * 0.11);

  g.save();
  g.globalAlpha = power * flick;
  g.strokeStyle = P.fg;
  g.lineWidth = Math.max(1.5, U * 0.003);
  g.shadowColor = rgba(P.fg, 0.75);
  g.shadowBlur = U * 0.018;
  g.strokeRect(bx, by, bw, bh);

  // Top terminal status header
  const mono = 'ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace';
  const hdrSize = Math.max(13, Math.round(U * 0.024));
  g.font = `700 ${hdrSize}px ${mono}`;
  g.textBaseline = 'middle';
  g.fillStyle = P.accent2;
  g.textAlign = 'left';
  const hdrY = by + hdrSize * 1.4;
  g.fillText('SYS://PHOSPHOR-03  READY', bx + U * 0.03, hdrY);
  g.textAlign = 'right';
  g.fillStyle = P.fg;
  const tc = `${String(Math.floor(t)).padStart(2, '0')}:${String(Math.floor((t % 1) * 100)).padStart(2, '0')}`;
  g.fillText(`T+${tc}s`, bx + bw - U * 0.03, hdrY);

  // Header divider rule
  const divY = hdrY + hdrSize * 1.1;
  g.strokeStyle = rgba(P.fg, 0.65);
  g.beginPath();
  g.moveTo(bx + U * 0.025, divY);
  g.lineTo(bx + bw - U * 0.025, divY);
  g.stroke();

  // Typed Title with phosphor bloom
  const titleSize = Math.max(24, Math.round(U * 0.068));
  g.font = `800 ${titleSize}px ${mono}`;
  const titleMaxW = bw - U * 0.08;
  const titleLines = wrapText(g, cfg.title.toUpperCase(), titleMaxW, 3);
  const totalTitleChars = titleLines.reduce((a, s) => a + s.length, 0) || 1;
  const titleEnd = Math.min(DUR * 0.42, 1.0);
  const visibleTitle = Math.max(1, Math.ceil(totalTitleChars * clamp(0.18 + 0.82 * eo(seg(t, 0, titleEnd)))));

  g.textAlign = 'left';
  g.textBaseline = 'top';
  let ty = divY + U * 0.055;
  let rem = visibleTitle;
  for (let i = 0; i < titleLines.length; i++) {
    const segStr = titleLines[i].slice(0, Math.max(0, rem));
    rem -= titleLines[i].length;
    g.fillStyle = P.accent;
    g.shadowColor = rgba(P.fg, 0.9);
    g.shadowBlur = U * 0.026;
    g.fillText(segStr, bx + U * 0.04, ty);
    ty += titleSize * 1.22;
  }

  // Blinking cursor right after title or active line
  const lineSize = Math.max(15, Math.round(U * 0.033));
  g.font = `600 ${lineSize}px ${mono}`;
  let ly = ty + U * 0.04;
  const lines = cfg.lines || [];
  const lineSpan = Math.max(0.25, (DUR * 0.78 - titleEnd * 0.5) / Math.max(1, lines.length));
  for (let i = 0; i < lines.length; i++) {
    const startT = titleEnd * 0.45 + i * lineSpan * 0.72;
    const p = seg(t, startT, startT + lineSpan * 0.85);
    if (p <= 0 && i > 0) continue;
    const text = `> ${lines[i]}`;
    const shown = text.slice(0, Math.max(2, Math.ceil(text.length * clamp(p, 0.15, 1))));
    const wrapped = wrapText(g, shown, titleMaxW, 2);
    g.fillStyle = i % 2 === 0 ? P.fg : P.accent2;
    g.shadowColor = rgba(i % 2 === 0 ? P.fg : P.accent2, 0.7);
    g.shadowBlur = U * 0.014;
    for (const wl of wrapped) {
      if (ly + lineSize > by + bh - U * 0.09) break;
      g.fillText(wl, bx + U * 0.04, ly);
      ly += lineSize * 1.38;
    }
    ly += lineSize * 0.25;
  }

  // Blinking block cursor
  if (Math.floor(t * 4) % 2 === 0 && ly < by + bh - U * 0.05) {
    g.fillStyle = P.accent;
    g.fillRect(bx + U * 0.04, ly, lineSize * 0.65, lineSize * 1.05);
  }

  // Bottom ASCII progress gauge
  const barY = by + bh - U * 0.05;
  const slots = 24;
  const filled = Math.max(1, Math.round(slots * clamp(t / Math.max(0.01, DUR))));
  const barStr = '[' + '#'.repeat(filled) + '-'.repeat(slots - filled) + ']';
  g.font = `600 ${hdrSize}px ${mono}`;
  g.fillStyle = P.muted;
  g.shadowBlur = 0;
  g.fillText(barStr, bx + U * 0.04, barY);
  g.restore();

  // Horizontal CRT scanlines (3px period)
  g.fillStyle = 'rgba(0,0,0,0.28)';
  for (let y = ry; y < ry + rh; y += 3) {
    g.fillRect(rx, y, rw, 1);
  }

  // Subtle curved glass highlight & corner vignette
  const sheen = g.createRadialGradient(rx + rw * 0.22, ry + rh * 0.16, 0, rx + rw * 0.22, ry + rh * 0.16, U * 0.65);
  sheen.addColorStop(0, 'rgba(255,245,220,0.08)');
  sheen.addColorStop(1, 'rgba(255,245,220,0)');
  g.fillStyle = sheen;
  g.fillRect(rx, ry, rw, rh);

  const vig = g.createRadialGradient(W * 0.5, H * 0.5, U * 0.28, W * 0.5, H * 0.5, Math.max(rw, rh) * 0.72);
  vig.addColorStop(0, 'rgba(0,0,0,0)');
  vig.addColorStop(1, 'rgba(0,0,0,0.52)');
  g.fillStyle = vig;
  g.fillRect(rx, ry, rw, rh);
  g.restore();

  // Crisp inner bezel rim
  rr(g, rx, ry, rw, rh, rad);
  g.strokeStyle = rgba(P.fg, 0.35);
  g.lineWidth = Math.max(2, U * 0.004);
  g.stroke();
}
""",
    },
    "blueprint": {
        "summary": (
            "Cyanotype architectural drafting sheet with draw-on polylines, 45-degree hatching, and dimension callouts."
        ),
        "palette": {
            "bg": "#0c2d5c",
            "surface": "#123c78",
            "fg": "#f0f6ff",
            "accent": "#78c8ff",
            "accent2": "#ffe082",
            "muted": "#3b6eb0",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const m = Math.round(U * 0.055);

  // Cyanotype gradient ground
  const bg = g.createRadialGradient(W * 0.45, H * 0.38, 0, W * 0.5, H * 0.5, Math.max(W, H) * 0.8);
  bg.addColorStop(0, P.surface);
  bg.addColorStop(1, P.bg);
  g.fillStyle = bg;
  g.fillRect(0, 0, W, H);

  // Drafting minor/major grid
  const step = Math.max(20, Math.round(U * 0.045));
  g.lineWidth = 1;
  for (let pass = 0; pass < 2; pass++) {
    g.strokeStyle = pass ? rgba(P.accent, 0.24) : rgba(P.accent, 0.1);
    g.beginPath();
    for (let x = 0, i = 0; x <= W; x += step, i++) {
      if ((i % 4 === 0) !== !!pass) continue;
      g.moveTo(x + 0.5, 0); g.lineTo(x + 0.5, H);
    }
    for (let y = 0, j = 0; y <= H; y += step, j++) {
      if ((j % 4 === 0) !== !!pass) continue;
      g.moveTo(0, y + 0.5); g.lineTo(W, y + 0.5);
    }
    g.stroke();
  }

  // Outer blueprint border drawn progressively by polyline length
  const framePts = [[m, m], [W - m, m], [W - m, H - m], [m, H - m], [m, m]];
  const frameU = clamp(0.35 + 0.65 * eo(seg(t, 0, Math.min(0.9, DUR * 0.35))));
  const [fPart, fNib] = truncPoly(framePts, frameU);
  g.strokeStyle = P.fg;
  g.lineWidth = Math.max(2, U * 0.004);
  strokePoly(g, fPart);
  g.strokeStyle = rgba(P.fg, 0.45);
  g.lineWidth = 1;
  g.strokeRect(m + 8, m + 8, W - (m + 8) * 2, H - (m + 8) * 2);

  // Isometric architectural schematic with 45-degree section hatching
  const cx = W * 0.5;
  const cy = H > W ? H * 0.28 : H * 0.42;
  const r = U * 0.16;
  const rot = t * 0.25;
  const hexPts = [];
  for (let i = 0; i <= 6; i++) {
    const a = rot + (i * TAU) / 6;
    hexPts.push([cx + Math.cos(a) * r, cy + Math.sin(a) * r * 0.72]);
  }
  // 45-degree hatching clipped inside schematic
  g.save();
  g.beginPath();
  hexPts.forEach(([x, y], i) => (i ? g.lineTo(x, y) : g.moveTo(x, y)));
  g.closePath();
  g.clip();
  g.strokeStyle = rgba(P.accent, 0.35);
  g.lineWidth = 1;
  const hSp = Math.max(8, Math.round(U * 0.014));
  g.beginPath();
  for (let d = -r * 3; d <= r * 3; d += hSp) {
    g.moveTo(cx + d - r, cy - r);
    g.lineTo(cx + d + r, cy + r);
  }
  g.stroke();
  g.restore();

  // Draw-on outer wireframe + centerlines
  const geoU = clamp(0.25 + 0.75 * eo(seg(t, 0.05, Math.min(1.4, DUR * 0.55))));
  const [gPart, gNib] = truncPoly(hexPts, geoU);
  g.strokeStyle = P.fg;
  g.lineWidth = Math.max(2.2, U * 0.0045);
  strokePoly(g, gPart);

  // Dashed center crosshairs
  g.save();
  g.setLineDash([14, 6, 3, 6]);
  g.strokeStyle = rgba(P.accent, 0.7);
  g.lineWidth = 1.2;
  g.beginPath();
  g.moveTo(cx - r * 1.45, cy); g.lineTo(cx + r * 1.45, cy);
  g.moveTo(cx, cy - r * 1.15); g.lineTo(cx, cy + r * 1.15);
  g.stroke();
  g.restore();

  // Glowing drafting nibs
  for (const nib of [fNib, gNib]) {
    if (!nib) continue;
    g.save();
    g.fillStyle = P.accent2;
    g.shadowColor = P.accent2;
    g.shadowBlur = U * 0.025;
    g.beginPath();
    g.arc(nib[0], nib[1], Math.max(3, U * 0.007), 0, TAU);
    g.fill();
    g.restore();
  }

  // Title block & callout lines
  const sans = 'system-ui, -apple-system, "Segoe UI", sans-serif';
  const mono = 'ui-monospace, Menlo, Consolas, monospace';
  const textX = m + U * 0.055;
  const maxW = W - (m + U * 0.055) * 2;
  let y = H > W ? H * 0.46 : H * 0.62;

  // Dimension tag
  const tagSize = Math.max(12, Math.round(U * 0.022));
  g.font = `600 ${tagSize}px ${mono}`;
  g.fillStyle = P.accent;
  g.textAlign = 'left';
  g.textBaseline = 'top';
  g.fillText(`DWG NO. 01 // SCALE 1:${Math.round(W / 10)} // REV A`, textX, y);
  y += tagSize * 1.6;

  // Title with left-to-right drafting rule reveal
  const titleSize = Math.max(26, Math.round(U * 0.072));
  g.font = `800 ${titleSize}px ${sans}`;
  const tLines = wrapText(g, cfg.title.toUpperCase(), maxW, 3);
  const tReveal = eo(seg(t, 0, Math.min(0.65, DUR * 0.25)));
  g.fillStyle = P.fg;
  for (const tl of tLines) {
    g.save();
    g.globalAlpha = 0.3 + 0.7 * tReveal;
    g.fillText(tl, textX + (1 - tReveal) * U * 0.03, y);
    g.restore();
    y += titleSize * 1.15;
  }

  // Dimension underline with end ticks
  const ruleW = maxW * clamp(0.2 + 0.8 * eo(seg(t, 0.1, Math.min(1.0, DUR * 0.4))));
  g.strokeStyle = P.accent2;
  g.lineWidth = Math.max(1.5, U * 0.003);
  g.beginPath();
  g.moveTo(textX, y + 6); g.lineTo(textX + ruleW, y + 6);
  g.moveTo(textX, y); g.lineTo(textX, y + 12);
  g.moveTo(textX + ruleW, y); g.lineTo(textX + ruleW, y + 12);
  g.stroke();
  y += U * 0.04;

  // Spec lines as numbered technical callouts
  const lineSize = Math.max(15, Math.round(U * 0.032));
  g.font = `500 ${lineSize}px ${mono}`;
  const lines = cfg.lines || [];
  const span = Math.max(0.25, (DUR * 0.72) / Math.max(1, lines.length));
  for (let i = 0; i < lines.length; i++) {
    const p = eo(seg(t, 0.15 + i * span * 0.65, 0.15 + i * span * 0.65 + 0.45));
    const alpha = i === 0 ? 0.35 + 0.65 * p : p;
    if (alpha <= 0.01) continue;
    g.save();
    g.globalAlpha = alpha;
    const badge = String(i + 1).padStart(2, '0');
    g.strokeStyle = P.accent;
    g.lineWidth = 1.4;
    g.strokeRect(textX, y + 2, lineSize * 1.5, lineSize * 1.15);
    g.fillStyle = P.accent2;
    g.fillText(badge, textX + lineSize * 0.22, y + lineSize * 0.14);
    g.fillStyle = P.fg;
    const wrapped = wrapText(g, lines[i], maxW - lineSize * 2.1, 2);
    for (const wl of wrapped) {
      if (y + lineSize > H - m - U * 0.04) break;
      g.fillText(wl, textX + lineSize * 1.9, y + lineSize * 0.1);
      y += lineSize * 1.35;
    }
    y += lineSize * 0.3;
    g.restore();
  }
}
""",
    },
    "swiss-motion": {
        "summary": (
            "International Typographic Style kinetic grid with cubic-bezier snaps, bold color blocks, and crisp rules."
        ),
        "palette": {
            "bg": "#f4f1ea",
            "surface": "#e6e1d5",
            "fg": "#121212",
            "accent": "#d92b2b",
            "accent2": "#1d4ed8",
            "muted": "#6b675e",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const E = swissEase;
  const m = Math.round(U * 0.06);

  // Warm Swiss stock background
  g.fillStyle = P.bg;
  g.fillRect(0, 0, W, H);

  // 6x8 modular grid with crisp hairline rules
  const cols = 6, rows = H > W ? 10 : 6;
  const gw = (W - m * 2) / cols;
  const gh = (H - m * 2) / rows;
  g.strokeStyle = rgba(P.fg, 0.14);
  g.lineWidth = 1;
  g.beginPath();
  for (let c = 0; c <= cols; c++) {
    const x = Math.round(m + c * gw) + 0.5;
    g.moveTo(x, m); g.lineTo(x, H - m);
  }
  for (let r = 0; r <= rows; r++) {
    const y = Math.round(m + r * gh) + 0.5;
    g.moveTo(m, y); g.lineTo(W - m, y);
  }
  g.stroke();

  // Snapped Swiss accent block (cubic-bezier(.7,0,.2,1))
  const snap1 = E(seg(t, 0, Math.min(0.55, DUR * 0.25)));
  const blockW = gw * (2.2 + 0.8 * snap1);
  const blockH = gh * 2.0;
  g.fillStyle = P.accent;
  g.fillRect(m, m, blockW, blockH);

  // Secondary geometric disc snapped into opposite corner
  const snap2 = E(seg(t, 0.15, Math.min(0.85, DUR * 0.4)));
  const discR = U * (0.06 + 0.045 * snap2);
  g.fillStyle = P.accent2;
  g.beginPath();
  g.arc(W - m - discR * 1.1, m + gh * 1.0, discR, 0, TAU);
  g.fill();

  // Bold vertical Swiss index bar
  const barProg = E(seg(t, 0.05, Math.min(1.0, DUR * 0.5)));
  g.fillStyle = P.fg;
  g.fillRect(m, m + blockH + gh * 0.25, (W - m * 2) * (0.25 + 0.75 * barProg), Math.max(4, U * 0.008));

  // Index label inside accent block
  const sans = '"Helvetica Neue", Helvetica, Arial, system-ui, sans-serif';
  const idxSize = Math.max(18, Math.round(U * 0.045));
  g.font = `900 ${idxSize}px ${sans}`;
  g.fillStyle = P.bg;
  g.textAlign = 'left';
  g.textBaseline = 'top';
  g.fillText('01 / GRID', m + U * 0.025, m + U * 0.025);

  // Clipped rising kinetic title
  const titleY = m + blockH + gh * 0.6;
  const titleSize = Math.max(30, Math.round(U * 0.088));
  g.font = `900 ${titleSize}px ${sans}`;
  const tLines = wrapText(g, cfg.title, W - m * 2, 3);
  let y = titleY;
  for (let i = 0; i < tLines.length; i++) {
    const k = E(seg(t, 0.04 * i, 0.04 * i + Math.min(0.55, DUR * 0.24)));
    const lh = titleSize * 1.08;
    g.save();
    g.beginPath();
    g.rect(m, y - 4, W - m * 2, lh + 8);
    g.clip();
    g.fillStyle = P.fg;
    g.fillText(tLines[i], m, y + (1 - (0.3 + 0.7 * k)) * lh);
    g.restore();
    y += lh;
  }

  // Modular line rows with stepped cell reveal
  y += U * 0.045;
  const lineSize = Math.max(16, Math.round(U * 0.036));
  const lines = cfg.lines || [];
  const stepDur = Math.max(0.22, (DUR * 0.65) / Math.max(1, lines.length));
  for (let i = 0; i < lines.length; i++) {
    const k = E(seg(t, 0.22 + i * stepDur * 0.7, 0.22 + i * stepDur * 0.7 + 0.35));
    const vis = i === 0 ? 0.35 + 0.65 * k : k;
    if (vis <= 0.01) continue;
    g.save();
    g.globalAlpha = vis;
    g.strokeStyle = P.fg;
    g.lineWidth = 1.5;
    g.beginPath();
    g.moveTo(m, y); g.lineTo(m + (W - m * 2) * vis, y);
    g.stroke();

    g.font = `700 ${Math.round(lineSize * 0.72)}px ${sans}`;
    g.fillStyle = P.accent;
    g.fillText(String(i + 1).padStart(2, '0'), m, y + U * 0.018);

    g.font = `600 ${lineSize}px ${sans}`;
    g.fillStyle = P.fg;
    const wrapped = wrapText(g, lines[i], W - m * 2 - U * 0.09, 2);
    let ly = y + U * 0.014;
    for (const wl of wrapped) {
      if (ly + lineSize > H - m) break;
      g.fillText(wl, m + U * 0.085, ly);
      ly += lineSize * 1.28;
    }
    y = ly + U * 0.025;
    g.restore();
  }
}
""",
    },
    "bauhaus-shapes": {
        "summary": (
            "Primary-color Bauhaus composition with diagonal ramp, concentric tangent discs, and clipped kinetic type."
        ),
        "palette": {
            "bg": "#f5efe1",
            "surface": "#e8dfc8",
            "fg": "#141414",
            "accent": "#d62828",
            "accent2": "#f2b705",
            "muted": "#1e4fa3",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const m = Math.round(U * 0.06);

  // Cream Bauhaus ground
  g.fillStyle = P.bg;
  g.fillRect(0, 0, W, H);

  // Yellow square sliding in with back ease (adapted from bauhaus-shapes/demo/film.js)
  const sqK = back(seg(t, 0, Math.min(0.65, DUR * 0.28)), 1.2);
  const sqS = U * 0.34;
  g.fillStyle = P.accent2;
  g.fillRect(lerp(-sqS * 0.35, -sqS * 0.08, sqK), m, sqS, sqS);

  // Blue structural bar at bottom-right
  const barK = eo(seg(t, 0.1, Math.min(0.9, DUR * 0.38)));
  g.fillStyle = P.muted;
  g.fillRect(W - U * 0.16 * (0.35 + 0.65 * barK), H * 0.56, U * 0.16, H * 0.44);

  // Diagonal ramp + rolling concentric tangent discs
  const ax = 0, ay = H * 0.88, bx = W, by = H * 0.58;
  const rl = Math.hypot(bx - ax, by - ay);
  const ux = (bx - ax) / rl, uy = (by - ay) / rl;
  const nx = uy, ny = -ux;

  // Construction lines
  g.strokeStyle = P.fg;
  g.lineWidth = Math.max(2, U * 0.0045);
  g.beginPath();
  g.moveTo(ax, ay); g.lineTo(bx, by);
  g.moveTo(m + sqS * 0.62, 0); g.lineTo(m + sqS * 0.62, H * 0.55);
  g.moveTo(0, m + sqS); g.lineTo(W * 0.82, m + sqS);
  g.stroke();

  // Concentric tangent discs growing and rolling up the diagonal ramp
  const rollK = clamp(0.18 + 0.72 * eio(seg(t, 0, DUR)));
  const sPos = rl * rollK;
  const outerR = U * (0.075 + 0.075 * rollK);
  const ringCols = [P.accent, P.accent2, P.muted, P.bg, P.fg];
  const tx = ax + ux * sPos, ty = ay + uy * sPos;
  for (let k = 0; k < 4; k++) {
    const r = outerR * Math.pow(0.72, k);
    g.fillStyle = ringCols[k % ringCols.length];
    g.beginPath();
    g.arc(tx + nx * r, ty + ny * r, r, 0, TAU);
    g.fill();
  }

  // Red dropping circle accent near title
  const dropK = eo(seg(t, 0.08, Math.min(0.6, DUR * 0.24)));
  const dotR = U * 0.045;
  g.fillStyle = P.accent;
  g.beginPath();
  g.arc(W - m - dotR * 1.4, lerp(m, m + dotR * 2.2, dropK), dotR, 0, TAU);
  g.fill();

  // Geometric sans title rising from baseline clip
  const sans = '"Futura", "Avenir Next", system-ui, sans-serif';
  const titleSize = Math.max(30, Math.round(U * 0.088));
  g.font = `900 ${titleSize}px ${sans}`;
  g.textAlign = 'left';
  g.textBaseline = 'top';
  const maxW = W - m * 2;
  const tLines = wrapText(g, cfg.title.toUpperCase(), maxW, 3);
  let y = m + U * 0.07;
  for (let i = 0; i < tLines.length; i++) {
    const k = eo(seg(t, 0.06 * i, 0.06 * i + Math.min(0.55, DUR * 0.25)));
    const lh = titleSize * 1.12;
    g.save();
    g.beginPath();
    g.rect(m, y - 4, maxW, lh + 8);
    g.clip();
    g.fillStyle = P.fg;
    g.fillText(tLines[i], m, y + (1 - (0.35 + 0.65 * k)) * lh);
    g.restore();
    y += lh;
  }

  // Staggered caption lines below the yellow anchor block
  y = Math.max(y + U * 0.05, m + sqS + U * 0.055);
  const lineSize = Math.max(16, Math.round(U * 0.036));
  g.font = `700 ${lineSize}px ${sans}`;
  const lines = cfg.lines || [];
  const span = Math.max(0.25, (DUR * 0.68) / Math.max(1, lines.length));
  for (let i = 0; i < lines.length; i++) {
    const k = eo(seg(t, 0.18 + i * span * 0.65, 0.18 + i * span * 0.65 + 0.4));
    const vis = i === 0 ? 0.4 + 0.6 * k : k;
    if (vis <= 0.01) continue;
    g.save();
    g.globalAlpha = vis;
    g.fillStyle = ringCols[i % 3];
    g.fillRect(m, y + lineSize * 0.22, lineSize * 0.6, lineSize * 0.6);
    g.fillStyle = P.fg;
    const wrapped = wrapText(g, lines[i], maxW - lineSize * 1.2 - U * 0.12, 2);
    for (const wl of wrapped) {
      if (y + lineSize > H - m) break;
      g.fillText(wl, m + lineSize * 1.0, y);
      y += lineSize * 1.32;
    }
    y += lineSize * 0.25;
    g.restore();
  }
}
""",
    },
    "dark-keynote": {
        "summary": (
            "Dark obsidian keynote stage with radial spotlight, fine grid, top-lit UI panels, and specular light sweep."
        ),
        "palette": {
            "bg": "#0a0b0f",
            "surface": "#141824",
            "fg": "#e8eaf0",
            "accent": "#b7f34a",
            "accent2": "#3b4cca",
            "muted": "#8a90a0",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const m = Math.round(U * 0.065);

  // Near-black stage gradient + cool ambient light patch (adapted from dark-keynote/demo/engine.js)
  g.fillStyle = P.bg;
  g.fillRect(0, 0, W, H);
  const stage = g.createRadialGradient(W * 0.5, H * 0.3, 0, W * 0.5, H * 0.35, Math.max(W, H) * 0.78);
  stage.addColorStop(0, mix(P.surface, '#2a3248', 0.35));
  stage.addColorStop(1, rgba(P.bg, 0));
  g.fillStyle = stage;
  g.fillRect(0, 0, W, H);

  const cool = g.createRadialGradient(W * 0.8, H * 0.14, 0, W * 0.8, H * 0.14, U * 0.85);
  cool.addColorStop(0, rgba(P.accent2, 0.22));
  cool.addColorStop(1, rgba(P.accent2, 0));
  g.fillStyle = cool;
  g.fillRect(0, 0, W, H);

  // Subtle thin-line major/minor grid
  const step = Math.max(24, Math.round(U * 0.045));
  g.lineWidth = 1;
  for (let pass = 0; pass < 2; pass++) {
    g.strokeStyle = pass ? 'rgba(255,255,255,0.065)' : 'rgba(255,255,255,0.028)';
    g.beginPath();
    for (let x = 0, i = 0; x <= W; x += step, i++) {
      if ((i % 4 === 0) !== !!pass) continue;
      g.moveTo(x + 0.5, 0); g.lineTo(x + 0.5, H);
    }
    for (let y = 0, j = 0; y <= H; y += step, j++) {
      if ((j % 4 === 0) !== !!pass) continue;
      g.moveTo(0, y + 0.5); g.lineTo(W, y + 0.5);
    }
    g.stroke();
  }

  // Hero top-lit panel card
  const cardX = m, cardW = W - m * 2;
  const cardY = H > W ? H * 0.14 : H * 0.12;
  const cardH = H > W ? H * 0.72 : H * 0.76;
  const rad = Math.round(U * 0.028);

  const settle = spring(seg(t, 0, Math.min(0.9, DUR * 0.35)) * 1.4, 7, 0.45);
  const offsetY = (1 - clamp(settle, 0.4, 1.05)) * U * 0.05;

  g.save();
  g.translate(0, offsetY);
  // Panel drop shadow + top-lit gradient
  g.shadowColor = 'rgba(0,0,0,0.55)';
  g.shadowBlur = U * 0.045;
  g.shadowOffsetY = U * 0.016;
  const pg = g.createLinearGradient(0, cardY, 0, cardY + cardH);
  pg.addColorStop(0, mix(P.surface, '#2f374d', 0.35));
  pg.addColorStop(0.18, P.surface);
  pg.addColorStop(1, mix(P.bg, P.surface, 0.75));
  g.fillStyle = pg;
  rr(g, cardX, cardY, cardW, cardH, rad);
  g.fill();
  g.shadowColor = 'transparent';

  // 1px stroke + bright top inner highlight
  g.strokeStyle = 'rgba(255,255,255,0.12)';
  g.lineWidth = 1.2;
  rr(g, cardX + 0.5, cardY + 0.5, cardW - 1, cardH - 1, rad);
  g.stroke();
  g.strokeStyle = 'rgba(255,255,255,0.22)';
  g.beginPath();
  g.moveTo(cardX + rad, cardY + 1.5);
  g.lineTo(cardX + cardW - rad, cardY + 1.5);
  g.stroke();

  // Diagonal specular light-sweep across the panel
  const sweep = (t / Math.max(0.1, DUR)) * 1.4 - 0.2;
  g.save();
  rr(g, cardX, cardY, cardW, cardH, rad);
  g.clip();
  const sx = cardX + sweep * cardW;
  const swg = g.createLinearGradient(sx - U * 0.18, cardY, sx + U * 0.18, cardY + cardH * 0.4);
  swg.addColorStop(0, 'rgba(255,255,255,0)');
  swg.addColorStop(0.5, rgba(P.accent, 0.11));
  swg.addColorStop(1, 'rgba(255,255,255,0)');
  g.fillStyle = swg;
  g.fillRect(cardX, cardY, cardW, cardH);
  g.restore();

  // Glowing single-accent pill badge
  const padX = cardX + U * 0.055;
  let y = cardY + U * 0.06;
  const pillW = U * 0.24, pillH = Math.max(24, U * 0.044);
  g.save();
  g.shadowColor = rgba(P.accent, 0.65);
  g.shadowBlur = U * 0.025;
  g.fillStyle = P.accent;
  rr(g, padX, y, pillW, pillH, pillH * 0.5);
  g.fill();
  g.restore();

  const sans = 'system-ui, -apple-system, "Inter", sans-serif';
  const mono = 'ui-monospace, Menlo, Consolas, monospace';
  g.font = `800 ${Math.max(11, Math.round(pillH * 0.48))}px ${mono}`;
  g.fillStyle = P.bg;
  g.textAlign = 'center';
  g.textBaseline = 'middle';
  g.fillText('KEYNOTE // LIVE', padX + pillW * 0.5, y + pillH * 0.52);

  // Hero title
  y += pillH + U * 0.045;
  const titleSize = Math.max(28, Math.round(U * 0.08));
  g.font = `800 ${titleSize}px ${sans}`;
  g.fillStyle = P.fg;
  g.textAlign = 'left';
  g.textBaseline = 'top';
  const maxW = cardW - U * 0.11;
  const tLines = wrapText(g, cfg.title, maxW, 3);
  for (const tl of tLines) {
    g.fillText(tl, padX, y);
    y += titleSize * 1.15;
  }

  // Accent progress bar
  y += U * 0.025;
  const pFrac = clamp(0.15 + 0.85 * eo(seg(t, 0, DUR)));
  g.fillStyle = 'rgba(255,255,255,0.08)';
  rr(g, padX, y, maxW, 4, 2);
  g.fill();
  g.fillStyle = P.accent;
  rr(g, padX, y, maxW * pFrac, 4, 2);
  g.fill();
  y += U * 0.045;

  // Sub-cards for each line
  const lines = cfg.lines || [];
  const lineSize = Math.max(15, Math.round(U * 0.033));
  const rowSpan = Math.max(0.22, (DUR * 0.68) / Math.max(1, lines.length));
  for (let i = 0; i < lines.length; i++) {
    const k = eo(seg(t, 0.12 + i * rowSpan * 0.65, 0.12 + i * rowSpan * 0.65 + 0.42));
    const vis = i === 0 ? 0.35 + 0.65 * k : k;
    if (vis <= 0.01) continue;
    g.font = `500 ${lineSize}px ${sans}`;
    const wrapped = wrapText(g, lines[i], maxW - U * 0.09, 2);
    const boxH = wrapped.length * lineSize * 1.32 + U * 0.032;
    if (y + boxH > cardY + cardH - U * 0.03) break;
    g.save();
    g.globalAlpha = vis;
    g.fillStyle = 'rgba(255,255,255,0.045)';
    g.strokeStyle = 'rgba(255,255,255,0.1)';
    g.lineWidth = 1;
    rr(g, padX, y, maxW, boxH, Math.round(U * 0.016));
    g.fill();
    g.stroke();
    // Accent dot
    g.fillStyle = P.accent;
    g.beginPath();
    g.arc(padX + U * 0.028, y + boxH * 0.5, Math.max(3.5, U * 0.007), 0, TAU);
    g.fill();
    g.fillStyle = P.fg;
    let ly = y + U * 0.016;
    for (const wl of wrapped) {
      g.fillText(wl, padX + U * 0.055, ly);
      ly += lineSize * 1.32;
    }
    g.restore();
    y += boxH + U * 0.02;
  }
  g.restore();
}
""",
    },
    "hologram-hud": {
        "summary": (
            "Translucent telemetry HUD with viewfinder corners, parallax tick rulers,"
            " rotating target lock, and readouts."
        ),
        "palette": {
            "bg": "#030b12",
            "surface": "#061826",
            "fg": "#d8f6ff",
            "accent": "#38e8ff",
            "accent2": "#ffaa33",
            "muted": "#1f7894",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const m = Math.round(U * 0.05);

  // Deep telemetry field + central radial glow (adapted from hologram-hud/demo/engine/hud.js)
  g.fillStyle = P.bg;
  g.fillRect(0, 0, W, H);
  const glow = g.createRadialGradient(W * 0.5, H * 0.45, 0, W * 0.5, H * 0.45, Math.max(W, H) * 0.65);
  glow.addColorStop(0, mix(P.surface, P.accent, 0.14));
  glow.addColorStop(1, rgba(P.bg, 0));
  g.fillStyle = glow;
  g.fillRect(0, 0, W, H);

  // Parallax dot grid
  const step = Math.max(28, Math.round(U * 0.05));
  const px = (t * 16) % step;
  g.fillStyle = rgba(P.muted, 0.35);
  for (let y = -step + px; y < H + step; y += step) {
    for (let x = -step + px; x < W + step; x += step) {
      g.fillRect(x - 1, y - 1, 2, 2);
    }
  }

  // Viewfinder corner brackets & side tick rulers
  g.save();
  g.strokeStyle = rgba(P.accent, 0.72);
  g.lineWidth = Math.max(1.5, U * 0.003);
  const cL = U * 0.065;
  hudCorners(g, m, m, W - m, H - m, cL);

  g.strokeStyle = rgba(P.muted, 0.65);
  g.lineWidth = 1;
  g.beginPath();
  const tOff = (t * 24) % 18;
  for (let y = m + cL + tOff; y < H - m - cL; y += 18) {
    const big = Math.round((y - tOff) / 18) % 5 === 0;
    const len = big ? 14 : 7;
    g.moveTo(m + 8, y); g.lineTo(m + 8 + len, y);
    g.moveTo(W - m - 8, y); g.lineTo(W - m - 8 - len, y);
  }
  g.stroke();

  // Top & bottom telemetry bar
  const mono = 'ui-monospace, Menlo, Consolas, monospace';
  const sans = 'system-ui, -apple-system, sans-serif';
  const hudFont = Math.max(12, Math.round(U * 0.022));
  g.font = `600 ${hudFont}px ${mono}`;
  g.fillStyle = rgba(P.accent, 0.85);
  g.textBaseline = 'middle';
  g.textAlign = 'left';
  g.fillText(`HUD // TRACK ${Math.round(clamp(t / Math.max(0.01, DUR)) * 100)}%`, m + 18, m + 18);
  g.textAlign = 'right';
  g.fillStyle = P.accent2;
  g.fillText(`LOCK ${(t * 30).toFixed(0).padStart(4, '0')}`, W - m - 18, m + 18);

  // Rotating target lock reticle
  const rcx = W * 0.5, rcy = H > W ? H * 0.27 : H * 0.36;
  const lockK = eo(seg(t, 0, Math.min(0.85, DUR * 0.35)));
  const rScale = lerp(1.55, 1.0, lockK);
  const rRot = lerp(Math.PI * 0.25, 0, lockK) + t * 0.18;
  const rRad = U * 0.13 * rScale;

  g.save();
  g.translate(rcx, rcy);
  g.rotate(rRot);
  g.strokeStyle = rgba(P.accent, 0.85);
  g.lineWidth = Math.max(1.8, U * 0.0035);
  hudCorners(g, -rRad, -rRad, rRad, rRad, rRad * 0.42);
  g.beginPath();
  g.arc(0, 0, rRad * 0.72, 0, TAU * 0.75);
  g.stroke();
  g.strokeStyle = rgba(P.accent2, 0.8);
  g.beginPath();
  g.arc(0, 0, rRad * 0.45, Math.PI * 0.2, Math.PI * 1.5);
  g.stroke();
  g.restore();

  // Translucent data backing plate for title & telemetry lines
  const plateX = m + U * 0.04;
  const plateW = W - (m + U * 0.04) * 2;
  const plateY = H > W ? H * 0.44 : H * 0.54;
  const plateH = H - plateY - m - U * 0.04;

  g.fillStyle = rgba(P.surface, 0.82);
  g.fillRect(plateX, plateY, plateW, plateH);
  g.strokeStyle = rgba(P.accent, 0.35);
  g.lineWidth = 1;
  g.strokeRect(plateX + 0.5, plateY + 0.5, plateW - 1, plateH - 1);
  g.strokeStyle = P.accent;
  g.lineWidth = 2;
  hudCorners(g, plateX, plateY, plateX + plateW, plateY + plateH, 14);

  // Horizontal scanning laser line across plate
  const scanY = plateY + ((t * 0.45) % 1) * plateH;
  g.strokeStyle = rgba(P.accent, 0.35);
  g.lineWidth = 2;
  g.beginPath();
  g.moveTo(plateX, scanY); g.lineTo(plateX + plateW, scanY);
  g.stroke();

  // Title & telemetry lines inside plate
  let y = plateY + U * 0.04;
  const tx = plateX + U * 0.04;
  const maxW = plateW - U * 0.08;
  const titleSize = Math.max(24, Math.round(U * 0.072));
  g.font = `800 ${titleSize}px ${sans}`;
  g.textAlign = 'left';
  g.textBaseline = 'top';
  g.fillStyle = P.fg;
  g.shadowColor = rgba(P.accent, 0.65);
  g.shadowBlur = U * 0.016;
  for (const tl of wrapText(g, cfg.title.toUpperCase(), maxW, 3)) {
    g.fillText(tl, tx, y);
    y += titleSize * 1.15;
  }
  g.shadowBlur = 0;
  y += U * 0.025;

  const lineSize = Math.max(14, Math.round(U * 0.032));
  g.font = `600 ${lineSize}px ${mono}`;
  const lines = cfg.lines || [];
  const span = Math.max(0.22, (DUR * 0.7) / Math.max(1, lines.length));
  for (let i = 0; i < lines.length; i++) {
    const p = eo(seg(t, 0.1 + i * span * 0.65, 0.1 + i * span * 0.65 + 0.4));
    const vis = i === 0 ? 0.35 + 0.65 * p : p;
    if (vis <= 0.01) continue;
    g.save();
    g.globalAlpha = vis;
    g.fillStyle = P.accent2;
    g.fillText(`[0${i + 1}]`, tx, y);
    g.fillStyle = P.fg;
    for (const wl of wrapText(g, lines[i], maxW - lineSize * 3.2, 2)) {
      if (y + lineSize > plateY + plateH - U * 0.025) break;
      g.fillText(wl, tx + lineSize * 3.0, y);
      y += lineSize * 1.35;
    }
    y += lineSize * 0.2;
    g.restore();
  }
  g.restore();
}
""",
    },
}
