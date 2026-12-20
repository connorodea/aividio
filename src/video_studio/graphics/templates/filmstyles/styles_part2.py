"""MIT-adapted Canvas 2D template renderers (part 2 of 2: styles 7-12).

Adapted from MIT-licensed demo code in lemomo-ai/lemo-opuscar (Copyright (c) 2026 Lemomo / LemoLab):
- core/lib.js
- styles/risograph/demo/riso.js, draw.js
- styles/pop-art/demo/engine/pop.js
- styles/silkscreen-poster/demo/engine/silk.js, poster.js
- styles/halftone-dossier/demo/index.html
- styles/text-flash-cuts/demo/main.js
- styles/art-deco/demo/engine/deco.js, bulbs.js

No Markdown docs, prompts, fonts, audio, Clawd assets, or third-party media are included.
"""

from __future__ import annotations

STYLES_PART2: dict[str, dict[str, object]] = {
    "risograph": {
        "summary": (
            "Three-ink risograph print look on warm paper with halftone dots,"
            " plate misregistration, and drum-ink reveal."
        ),
        "palette": {
            "bg": "#f6f1e6",
            "surface": "#ebe3d2",
            "fg": "#1c2233",
            "accent": "#0078bf",
            "accent2": "#ff48b0",
            "muted": "#ffe800",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const m = Math.round(U * 0.065);

  // Warm uncoated riso paper ground + subtle deterministic paper fibres
  g.fillStyle = P.bg;
  g.fillRect(0, 0, W, H);
  const rnd = mulberry(42);
  g.strokeStyle = 'rgba(130,110,80,0.09)';
  g.lineWidth = 1;
  g.beginPath();
  for (let i = 0; i < 160; i++) {
    const fx = rnd() * W, fy = rnd() * H, fa = rnd() * Math.PI, fl = 6 + rnd() * 14;
    g.moveTo(fx, fy);
    g.lineTo(fx + Math.cos(fa) * fl, fy + Math.sin(fa) * fl);
  }
  g.stroke();

  // Drum-inking left-to-right reveal progress per plate (adapted from risograph/demo/riso.js)
  const sweepBlue = clamp(0.45 + 0.65 * eo(seg(t, 0, Math.min(0.9, DUR * 0.38))));
  const sweepYel = clamp(0.3 + 0.75 * eo(seg(t, 0.1, Math.min(1.1, DUR * 0.48))));
  const sweepPink = clamp(0.2 + 0.85 * eo(seg(t, 0.2, Math.min(1.3, DUR * 0.58))));

  // Multiply overprint of three misregistered spot-ink plates
  g.save();
  g.globalCompositeOperation = 'multiply';

  // Plate 1: Riso Yellow geometric banner + sun
  g.save();
  g.beginPath();
  g.rect(0, 0, W * sweepYel, H);
  g.clip();
  g.fillStyle = P.muted;
  g.fillRect(m - 5, m + 4, W - m * 2, U * 0.26);
  g.beginPath();
  g.arc(W * 0.72 + 4, H * 0.26 - 3, U * 0.14, 0, TAU);
  g.fill();
  g.restore();

  // Plate 2: Riso Blue diagonal band + halftone field
  g.save();
  g.beginPath();
  g.rect(0, 0, W * sweepBlue, H);
  g.clip();
  g.fillStyle = P.accent;
  g.beginPath();
  g.moveTo(m + 4, H * 0.68);
  g.lineTo(W - m + 4, H * 0.56);
  g.lineTo(W - m + 4, H - m);
  g.lineTo(m + 4, H - m);
  g.closePath();
  g.fill();
  // Blue halftone dots across upper area
  const dotSp = Math.max(12, Math.round(U * 0.022));
  g.fillStyle = rgba(P.accent, 0.45);
  for (let y = m; y < H * 0.55; y += dotSp) {
    for (let x = m; x < W - m; x += dotSp) {
      const r = (1 - y / (H * 0.6)) * dotSp * 0.22;
      if (r > 0.6) {
        g.beginPath();
        g.arc(x + (y % 2) * 3, y, r, 0, TAU);
        g.fill();
      }
    }
  }
  g.restore();

  // Plate 3: Fluorescent Pink overprint sun + accent stripe (overprints yellow->orange, blue->violet)
  g.save();
  g.beginPath();
  g.rect(0, 0, W * sweepPink, H);
  g.clip();
  g.fillStyle = P.accent2;
  g.beginPath();
  g.arc(W * 0.66 - 6, H * 0.29 + 5, U * 0.125, 0, TAU);
  g.fill();
  g.fillRect(m - 3, H * 0.52, (W - m * 2) * 0.52, U * 0.024);
  g.restore();

  // Misregistered overprint title (blue offset + pink offset + ink core)
  const sans = '"Arial Black", Impact, system-ui, sans-serif';
  const titleSize = Math.max(30, Math.round(U * 0.088));
  g.font = `900 ${titleSize}px ${sans}`;
  g.textAlign = 'left';
  g.textBaseline = 'top';
  const tx = m + U * 0.02;
  const maxW = W - m * 2 - U * 0.04;
  const tLines = wrapText(g, cfg.title.toUpperCase(), maxW, 3);
  let y = m + U * 0.045;
  const jitter = Math.sin(Math.floor(t * 12) * 1.7) * 1.4;
  for (const tl of tLines) {
    g.fillStyle = rgba(P.accent2, 0.8);
    g.fillText(tl, tx + 4 + jitter, y + 3);
    g.fillStyle = rgba(P.accent, 0.85);
    g.fillText(tl, tx - 3 - jitter, y - 2);
    g.fillStyle = P.fg;
    g.fillText(tl, tx, y);
    y += titleSize * 1.12;
  }
  g.restore();

  // Printed lines on clean paper card over the lower zone
  const cardY = Math.max(y + U * 0.06, H * 0.54);
  const cardH = H - cardY - m - U * 0.02;
  g.fillStyle = rgba(P.bg, 0.92);
  g.fillRect(m + U * 0.02, cardY, W - m * 2 - U * 0.04, cardH);
  g.strokeStyle = P.fg;
  g.lineWidth = Math.max(2, U * 0.004);
  g.strokeRect(m + U * 0.02, cardY, W - m * 2 - U * 0.04, cardH);

  const lineSize = Math.max(16, Math.round(U * 0.036));
  g.font = `700 ${lineSize}px system-ui, sans-serif`;
  let ly = cardY + U * 0.035;
  const lines = cfg.lines || [];
  const span = Math.max(0.22, (DUR * 0.68) / Math.max(1, lines.length));
  for (let i = 0; i < lines.length; i++) {
    const k = eo(seg(t, 0.14 + i * span * 0.65, 0.14 + i * span * 0.65 + 0.38));
    const vis = i === 0 ? 0.4 + 0.6 * k : k;
    if (vis <= 0.01) continue;
    g.save();
    g.globalAlpha = vis;
    g.fillStyle = i % 2 === 0 ? P.accent : P.accent2;
    g.beginPath();
    g.arc(m + U * 0.055, ly + lineSize * 0.45, lineSize * 0.24, 0, TAU);
    g.fill();
    g.fillStyle = P.fg;
    for (const wl of wrapText(g, lines[i], maxW - U * 0.09, 2)) {
      if (ly + lineSize > cardY + cardH - U * 0.02) break;
      g.fillText(wl, m + U * 0.095, ly);
      ly += lineSize * 1.32;
    }
    ly += lineSize * 0.24;
    g.restore();
  }
}
""",
    },
    "pop-art": {
        "summary": (
            "Comic pop-art layout with 45-degree Ben-Day dots, heavy black keylines,"
            " radial starburst, and punchy banners."
        ),
        "palette": {
            "bg": "#ffd21f",
            "surface": "#f8f2e2",
            "fg": "#141414",
            "accent": "#e4232b",
            "accent2": "#1e62b0",
            "muted": "#ffffff",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const m = Math.round(U * 0.05);

  // Bold yellow comic plate background
  g.fillStyle = P.bg;
  g.fillRect(0, 0, W, H);

  // Rotating radial comic starburst rays
  const cx = W * 0.5, cy = H * 0.36;
  const maxR = Math.hypot(W, H);
  const rays = 16;
  const baseA = t * 0.22;
  g.fillStyle = rgba(P.accent, 0.22);
  for (let i = 0; i < rays; i++) {
    const a0 = baseA + (i * TAU) / rays;
    const a1 = a0 + TAU / (rays * 2.2);
    g.beginPath();
    g.moveTo(cx, cy);
    g.lineTo(cx + Math.cos(a0) * maxR, cy + Math.sin(a0) * maxR);
    g.lineTo(cx + Math.cos(a1) * maxR, cy + Math.sin(a1) * maxR);
    g.closePath();
    g.fill();
  }

  // 45-degree Ben-Day halftone dots (adapted from pop-art/demo/engine/pop.js)
  const sp = Math.max(14, Math.round(U * 0.026));
  const dotR = sp * 0.24;
  g.fillStyle = rgba(P.accent, 0.55);
  for (let y = 0; y < H + sp; y += sp) {
    const off = (Math.floor(y / sp) % 2) * (sp * 0.5);
    for (let x = -sp; x < W + sp; x += sp) {
      g.beginPath();
      g.arc(x + off, y, dotR, 0, TAU);
      g.fill();
    }
  }

  // Thick black comic panel border
  const bw = Math.max(6, Math.round(U * 0.012));
  g.fillStyle = P.surface;
  g.fillRect(m, m, W - m * 2, H - m * 2);

  // Blue comic sky band inside panel
  g.fillStyle = P.accent2;
  g.fillRect(m, m, W - m * 2, (H - m * 2) * 0.42);
  // White Ben-Day dots on blue band
  g.fillStyle = rgba(P.muted, 0.28);
  for (let y = m + sp * 0.5; y < m + (H - m * 2) * 0.42; y += sp) {
    const off = (Math.floor(y / sp) % 2) * (sp * 0.5);
    for (let x = m + sp * 0.5; x < W - m; x += sp) {
      g.beginPath();
      g.arc(x + off, y, dotR * 0.85, 0, TAU);
      g.fill();
    }
  }

  // Keyline panel frame & horizontal split
  g.strokeStyle = P.fg;
  g.lineWidth = bw;
  g.strokeRect(m, m, W - m * 2, H - m * 2);
  g.beginPath();
  g.moveTo(m, m + (H - m * 2) * 0.42);
  g.lineTo(W - m, m + (H - m * 2) * 0.42);
  g.stroke();

  // Skewed punchy red banner for title with hard black offset shadow
  const popK = back(seg(t, 0, Math.min(0.55, DUR * 0.25)), 1.6);
  const scale = 0.72 + 0.28 * clamp(popK, 0, 1.15);
  const bx = W * 0.5, by = m + (H - m * 2) * 0.24;
  const banW = (W - m * 2) * 0.84;
  const banH = U * 0.26;

  g.save();
  g.translate(bx, by);
  g.rotate(-0.045);
  g.scale(scale, scale);
  // Hard black shadow
  g.fillStyle = P.fg;
  g.fillRect(-banW * 0.5 + 10, -banH * 0.5 + 10, banW, banH);
  // Red fill + thick black stroke
  g.fillStyle = P.accent;
  g.fillRect(-banW * 0.5, -banH * 0.5, banW, banH);
  g.strokeStyle = P.fg;
  g.lineWidth = bw * 0.85;
  g.strokeRect(-banW * 0.5, -banH * 0.5, banW, banH);

  // Comic headline text with black outline
  const comicFont = 'Impact, "Arial Black", system-ui, sans-serif';
  const titleSize = Math.max(28, Math.round(U * 0.082));
  g.font = `900 ${titleSize}px ${comicFont}`;
  g.textAlign = 'center';
  g.textBaseline = 'middle';
  const tLines = wrapText(g, cfg.title.toUpperCase(), banW - U * 0.08, 2);
  const startTY = -((tLines.length - 1) * titleSize * 1.05) * 0.5;
  for (let i = 0; i < tLines.length; i++) {
    const ty = startTY + i * titleSize * 1.08;
    g.lineWidth = Math.max(5, titleSize * 0.14);
    g.strokeStyle = P.fg;
    g.strokeText(tLines[i], 0, ty);
    g.fillStyle = P.bg;
    g.fillText(tLines[i], 0, ty);
  }
  g.restore();

  // Caption boxes in lower comic panel
  const lines = cfg.lines || [];
  const lineSize = Math.max(16, Math.round(U * 0.036));
  const boxX = m + U * 0.05;
  const boxW = W - (m + U * 0.05) * 2;
  let y = m + (H - m * 2) * 0.47;
  const span = Math.max(0.22, (DUR * 0.68) / Math.max(1, lines.length));
  for (let i = 0; i < lines.length; i++) {
    const k = back(seg(t, 0.14 + i * span * 0.65, 0.14 + i * span * 0.65 + 0.35), 1.4);
    const vis = i === 0 ? 0.45 + 0.55 * clamp(k, 0, 1) : clamp(k, 0, 1);
    if (vis <= 0.01) continue;
    g.font = `800 ${lineSize}px system-ui, sans-serif`;
    const wrapped = wrapText(g, lines[i].toUpperCase(), boxW - U * 0.07, 2);
    const bh = wrapped.length * lineSize * 1.3 + U * 0.035;
    if (y + bh > H - m - U * 0.03) break;
    g.save();
    g.globalAlpha = vis;
    g.fillStyle = P.fg;
    g.fillRect(boxX + 6, y + 6, boxW, bh);
    g.fillStyle = i % 2 === 0 ? P.bg : P.muted;
    g.fillRect(boxX, y, boxW, bh);
    g.strokeStyle = P.fg;
    g.lineWidth = Math.max(3, bw * 0.6);
    g.strokeRect(boxX, y, boxW, bh);
    g.fillStyle = P.fg;
    g.textAlign = 'left';
    g.textBaseline = 'top';
    let ly = y + U * 0.018;
    for (const wl of wrapped) {
      g.fillText(wl, boxX + U * 0.035, ly);
      ly += lineSize * 1.3;
    }
    g.restore();
    y += bh + U * 0.03;
  }
}
""",
    },
    "silkscreen-poster": {
        "summary": (
            "Layered screen-print poster on fibrous stock with ragged squeegee wipe reveals and registration marks."
        ),
        "palette": {
            "bg": "#f3ead8",
            "surface": "#e4d7be",
            "fg": "#1b1917",
            "accent": "#d94e28",
            "accent2": "#1e5f74",
            "muted": "#d49b38",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const m = Math.round(U * 0.06);

  // Cream fibrous poster stock
  g.fillStyle = P.bg;
  g.fillRect(0, 0, W, H);
  const rnd = mulberry(19);
  for (let i = 0; i < 220; i++) {
    g.fillStyle = rnd() < 0.5 ? 'rgba(255,255,248,0.35)' : 'rgba(120,95,65,0.1)';
    g.fillRect(rnd() * W, rnd() * H, 2 + rnd() * 5, 1.5);
  }

  // Ragged squeegee wipe helper (adapted from silkscreen-poster/demo/engine/silk.js wipeRegion)
  function clipSqueegee(p, seed) {
    const tail = U * 0.06;
    const front = -tail + clamp(p) * (H + tail * 2);
    g.beginPath();
    g.moveTo(0, 0);
    g.lineTo(W, 0);
    for (let x = W; x >= 0; x -= 12) {
      const n1 = hash(Math.floor(x / 12) * 7.13 + seed * 31.7);
      const n2 = hash(Math.floor(x / 36) * 3.7 + seed);
      const d = front - tail * (n1 * 0.65 + n2 * 0.35);
      g.lineTo(x, d);
    }
    g.closePath();
    g.clip();
  }

  // Ink layer 1: Deep teal screen block
  const p1 = clamp(0.45 + 0.65 * eo(seg(t, 0, Math.min(0.85, DUR * 0.38))));
  g.save();
  clipSqueegee(p1, 1);
  g.fillStyle = P.accent2;
  g.fillRect(m, m, W - m * 2, (H - m * 2) * 0.46);
  // Geometric arch cut-out
  g.fillStyle = P.muted;
  g.beginPath();
  g.arc(W * 0.5, m + (H - m * 2) * 0.46, (W - m * 2) * 0.36, Math.PI, 0);
  g.closePath();
  g.fill();
  g.restore();

  // Ink layer 2: Burnt vermilion screen band with slight misregistration
  const p2 = clamp(0.25 + 0.85 * eo(seg(t, 0.12, Math.min(1.1, DUR * 0.48))));
  g.save();
  clipSqueegee(p2, 2);
  g.fillStyle = P.accent;
  g.fillRect(m + 4, m + (H - m * 2) * 0.44, W - m * 2, U * 0.085);
  // Rising sun disc
  g.beginPath();
  g.arc(W * 0.5 + 3, m + (H - m * 2) * 0.25, U * 0.11, 0, TAU);
  g.fill();
  g.restore();

  // Ink layer 3: Charcoal typography screen
  const p3 = clamp(0.35 + 0.75 * eo(seg(t, 0.06, Math.min(0.95, DUR * 0.42))));
  g.save();
  clipSqueegee(p3, 3);
  const disp = 'Impact, "Arial Narrow", "Helvetica Neue", sans-serif';
  const titleSize = Math.max(32, Math.round(U * 0.095));
  g.font = `900 ${titleSize}px ${disp}`;
  g.textAlign = 'center';
  g.textBaseline = 'top';
  const tLines = wrapText(g, cfg.title.toUpperCase(), W - m * 2 - U * 0.06, 3);
  let y = m + (H - m * 2) * 0.56;
  g.fillStyle = P.fg;
  for (const tl of tLines) {
    g.fillText(tl, W * 0.5, y);
    y += titleSize * 1.06;
  }

  y += U * 0.03;
  const lineSize = Math.max(15, Math.round(U * 0.034));
  g.font = `700 ${lineSize}px system-ui, sans-serif`;
  const lines = cfg.lines || [];
  for (let i = 0; i < lines.length; i++) {
    const wrapped = wrapText(g, lines[i].toUpperCase(), W - m * 2 - U * 0.08, 2);
    g.fillStyle = i % 2 === 0 ? P.accent2 : P.fg;
    for (const wl of wrapped) {
      if (y + lineSize > H - m - U * 0.03) break;
      g.fillText(wl, W * 0.5, y);
      y += lineSize * 1.32;
    }
    y += lineSize * 0.18;
  }
  g.restore();

  // Dry-pull paper pinholes over ink (signature silkscreen finish)
  const pr = mulberry(99);
  g.fillStyle = P.bg;
  for (let k = 0; k < 140; k++) {
    g.globalAlpha = 0.28 + pr() * 0.35;
    g.beginPath();
    g.arc(m + pr() * (W - m * 2), m + pr() * (H - m * 2), 0.7 + pr() * 1.4, 0, TAU);
    g.fill();
  }
  g.globalAlpha = 1;

  // Corner print registration crosshairs
  g.strokeStyle = P.fg;
  g.lineWidth = 1.4;
  const marks = [
    [m * 0.5, m * 0.5], [W - m * 0.5, m * 0.5],
    [m * 0.5, H - m * 0.5], [W - m * 0.5, H - m * 0.5],
  ];
  for (const [rx, ry] of marks) {
    g.beginPath();
    g.arc(rx, ry, 7, 0, TAU);
    g.moveTo(rx - 12, ry); g.lineTo(rx + 12, ry);
    g.moveTo(rx, ry - 12); g.lineTo(rx, ry + 12);
    g.stroke();
  }
}
""",
    },
    "halftone-dossier": {
        "summary": (
            "Investigative manilla dossier card with halftone shading, animated redaction reveals,"
            " and stamped evidence badge."
        ),
        "palette": {
            "bg": "#f4ecdd",
            "surface": "#e8dcc4",
            "fg": "#1d2340",
            "accent": "#e8384f",
            "accent2": "#2e55d6",
            "muted": "#8c826d",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const m = Math.round(U * 0.055);

  // Manilla dossier paper
  g.fillStyle = P.bg;
  g.fillRect(0, 0, W, H);

  // Folder top tab & sheet outline
  const tabW = W * 0.42, tabH = U * 0.055;
  g.fillStyle = P.surface;
  g.beginPath();
  g.moveTo(m, m + tabH);
  g.lineTo(m + tabW * 0.1, m);
  g.lineTo(m + tabW, m);
  g.lineTo(m + tabW + tabH * 0.7, m + tabH);
  g.lineTo(W - m, m + tabH);
  g.lineTo(W - m, H - m);
  g.lineTo(m, H - m);
  g.closePath();
  g.fill();
  g.strokeStyle = P.fg;
  g.lineWidth = Math.max(2, U * 0.004);
  g.stroke();

  // Halftone shading block in upper-right corner
  const sp = Math.max(10, Math.round(U * 0.018));
  g.fillStyle = rgba(P.accent2, 0.28);
  for (let y = m + tabH + sp; y < m + tabH + U * 0.24; y += sp) {
    for (let x = W - m - U * 0.28; x < W - m - sp; x += sp) {
      const k = (x - (W - m - U * 0.28)) / (U * 0.28);
      g.beginPath();
      g.arc(x, y, k * sp * 0.34, 0, TAU);
      g.fill();
    }
  }

  // File classification header
  const mono = 'ui-monospace, Menlo, Consolas, monospace';
  const serif = 'Georgia, "Times New Roman", serif';
  const padX = m + U * 0.05;
  const maxW = W - (m + U * 0.05) * 2;
  g.font = `700 ${Math.max(12, Math.round(U * 0.022))}px ${mono}`;
  g.fillStyle = P.fg;
  g.textAlign = 'left';
  g.textBaseline = 'middle';
  g.fillText('CASE FILE // 04-A', m + U * 0.04, m + tabH * 0.54);

  // Title
  let y = m + tabH + U * 0.065;
  const titleSize = Math.max(26, Math.round(U * 0.075));
  g.font = `900 ${titleSize}px ${serif}`;
  g.textBaseline = 'top';
  g.fillStyle = P.fg;
  for (const tl of wrapText(g, cfg.title, maxW, 3)) {
    g.fillText(tl, padX, y);
    y += titleSize * 1.15;
  }

  // Ruled divider
  y += U * 0.02;
  g.strokeStyle = P.fg;
  g.lineWidth = 2;
  g.beginPath();
  g.moveTo(padX, y); g.lineTo(padX + maxW, y);
  g.stroke();
  y += U * 0.04;

  // Evidence lines with animated black redaction bars peeling away
  const lines = cfg.lines || [];
  const lineSize = Math.max(15, Math.round(U * 0.034));
  g.font = `600 ${lineSize}px ${mono}`;
  const span = Math.max(0.25, (DUR * 0.65) / Math.max(1, lines.length));
  for (let i = 0; i < lines.length; i++) {
    const peel = eo(seg(t, 0.12 + i * span * 0.7, 0.12 + i * span * 0.7 + 0.5));
    const wrapped = wrapText(g, `${i + 1}. ${lines[i]}`, maxW - U * 0.03, 2);
    for (const wl of wrapped) {
      if (y + lineSize > H - m - U * 0.12) break;
      g.fillStyle = P.fg;
      g.fillText(wl, padX, y);
      // Black redaction bar slides right to uncover text
      const rw = Math.min(maxW, g.measureText(wl).width + 12);
      const cover = 1 - peel;
      if (cover > 0.02) {
        g.fillStyle = P.fg;
        g.fillRect(padX + rw * peel, y - 2, rw * cover, lineSize * 1.18);
      }
      y += lineSize * 1.48;
    }
    y += lineSize * 0.25;
  }

  // Tilted ink stamp landing with back ease
  const stK = back(seg(t, Math.min(0.45, DUR * 0.2), Math.min(0.95, DUR * 0.45)), 1.9);
  const stS = lerp(1.9, 1.0, clamp(stK, 0.3, 1.12));
  const stA = clamp(0.25 + 0.75 * seg(t, 0.2, 0.6));
  const sx = W - m - U * 0.21, sy = H - m - U * 0.11;
  g.save();
  g.translate(sx, sy);
  g.rotate(-0.18);
  g.scale(stS, stS);
  g.globalAlpha = stA;
  const sw = U * 0.3, sh = U * 0.085;
  g.strokeStyle = P.accent;
  g.lineWidth = Math.max(3, U * 0.006);
  g.strokeRect(-sw * 0.5, -sh * 0.5, sw, sh);
  g.lineWidth = 1.5;
  g.strokeRect(-sw * 0.5 + 5, -sh * 0.5 + 5, sw - 10, sh - 10);
  g.font = `900 ${Math.max(14, Math.round(sh * 0.48))}px ${mono}`;
  g.fillStyle = P.accent;
  g.textAlign = 'center';
  g.textBaseline = 'middle';
  g.fillText('VERIFIED', 0, 1);
  g.restore();
}
""",
    },
    "text-flash-cuts": {
        "summary": (
            "High-contrast rhythmic flash-cut typography with beat-synced palette inversions and geometric slash rails."
        ),
        "palette": {
            "bg": "#0a0a0c",
            "surface": "#1b1b1f",
            "fg": "#f2efe8",
            "accent": "#d4162b",
            "accent2": "#f2efe8",
            "muted": "#8d8a84",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const m = Math.round(U * 0.065);

  // Beat-synced flash-cut cards (adapted from text-flash-cuts/demo/main.js: 150 BPM = 0.4s beat)
  const items = [cfg.title, ...(cfg.lines || [])].filter(Boolean);
  const segDur = Math.max(0.35, DUR / Math.max(1, items.length));
  const idx = Math.min(items.length - 1, Math.floor(t / segDur));
  const localT = t - idx * segDur;
  const localFrac = clamp(localT / segDur);

  // Three editorial card states + sharp 2-frame inversion flash on cut boundary
  const isFlash = localT < 0.075 && idx > 0;
  let bgCol = P.bg, fgCol = P.fg, accCol = P.accent;
  if (idx % 3 === 1) { bgCol = P.accent; fgCol = P.bg; accCol = P.fg; }
  else if (idx % 3 === 2) { bgCol = P.fg; fgCol = P.bg; accCol = P.accent; }
  if (isFlash) { const tmp = bgCol; bgCol = fgCol; fgCol = tmp; }

  g.fillStyle = bgCol;
  g.fillRect(0, 0, W, H);

  // Giant watermark card index in backdrop
  const serif = 'Georgia, "Times New Roman", serif';
  const sans = '"Arial Black", Impact, system-ui, sans-serif';
  g.save();
  g.font = `900 ${Math.round(U * 0.72)}px ${sans}`;
  g.fillStyle = rgba(accCol, 0.16);
  g.textAlign = 'right';
  g.textBaseline = 'bottom';
  g.fillText(String(idx + 1).padStart(2, '0'), W - m * 0.4, H + U * 0.06);
  g.restore();

  // Horizontal dialogue rail bars
  const railH = Math.max(4, Math.round(U * 0.01));
  const railW = (W - m * 2) * eo(seg(localFrac, 0, 0.35));
  g.fillStyle = accCol;
  g.fillRect(m, m * 1.4, Math.max(U * 0.15, railW), railH);
  g.fillRect(W - m - Math.max(U * 0.15, railW), H - m * 1.4 - railH, Math.max(U * 0.15, railW), railH);

  // Top chapter index strip
  const mono = 'ui-monospace, Menlo, Consolas, monospace';
  g.font = `700 ${Math.max(13, Math.round(U * 0.024))}px ${mono}`;
  g.fillStyle = fgCol;
  g.textAlign = 'left';
  g.textBaseline = 'top';
  const cutLabel = `CUT ${String(idx + 1).padStart(2, '0')} / ${String(items.length).padStart(2, '0')}`;
  g.fillText(cutLabel, m, m * 1.4 + railH + 10);

  // Active kinetic card text with slight punch scale on entry
  const punch = lerp(1.09, 1.0, eo(seg(localFrac, 0, 0.25)));
  const activeText = items[idx] || cfg.title;
  const fontSize = idx === 0 ? Math.max(34, Math.round(U * 0.105)) : Math.max(28, Math.round(U * 0.082));
  g.save();
  g.translate(W * 0.5, H * 0.48);
  g.scale(punch, punch);
  g.font = `900 ${fontSize}px ${idx === 0 ? sans : serif}`;
  g.textAlign = 'center';
  g.textBaseline = 'middle';
  const wrapped = wrapText(g, activeText.toUpperCase(), W - m * 2.4, 4);
  const blockH = wrapped.length * fontSize * 1.15;
  let cy = -blockH * 0.5 + fontSize * 0.55;
  g.fillStyle = fgCol;
  for (const wl of wrapped) {
    g.fillText(wl, 0, cy);
    cy += fontSize * 1.15;
  }
  g.restore();

  // Bottom title reference bar when showing lines
  g.font = `700 ${Math.max(13, Math.round(U * 0.024))}px ${mono}`;
  g.fillStyle = rgba(fgCol, 0.72);
  g.textAlign = 'right';
  g.textBaseline = 'bottom';
  g.fillText(cfg.title.toUpperCase().slice(0, 42), W - m, H - m * 1.4 - railH - 10);
}
""",
    },
    "art-deco": {
        "summary": (
            "1920s gilded Art Deco title card with banded metallic gold gradients, sliding sheen,"
            " sunbursts, and marquee bulbs."
        ),
        "palette": {
            "bg": "#0d0b09",
            "surface": "#171310",
            "fg": "#f2e8d5",
            "accent": "#c9a24b",
            "accent2": "#f3d98b",
            "muted": "#6f5220",
        },
        "render_js": r"""
function renderStyle(g, W, H, t, DUR, cfg) {
  const P = cfg.palette;
  const U = Math.min(W, H);
  const m = Math.round(U * 0.06);

  // Lacquer black ground + subtle warm center vignette
  g.fillStyle = P.bg;
  g.fillRect(0, 0, W, H);
  const glow = g.createRadialGradient(W * 0.5, H * 0.42, 0, W * 0.5, H * 0.42, Math.max(W, H) * 0.65);
  glow.addColorStop(0, mix(P.surface, P.muted, 0.22));
  glow.addColorStop(1, P.bg);
  g.fillStyle = glow;
  g.fillRect(0, 0, W, H);

  // Banded metallic gold gradient with animated sheen sweep (adapted from art-deco/demo/engine/deco.js)
  const sheen = 0.16 + 0.68 * ((t / Math.max(0.1, DUR)) % 1);
  function goldGrad(x0, y0, x1, y1, s) {
    const gr = g.createLinearGradient(x0, y0, x1, y1);
    const sc = clamp(s, 0.1, 0.9);
    gr.addColorStop(0, P.muted);
    gr.addColorStop(clamp(sc - 0.25), P.accent);
    gr.addColorStop(clamp(sc - 0.06), P.accent2);
    gr.addColorStop(sc, '#fff6dc');
    gr.addColorStop(clamp(sc + 0.1), P.accent);
    gr.addColorStop(1, P.muted);
    return gr;
  }

  // Radiating gilded Art Deco sunburst behind header
  const scx = W * 0.5, scy = H * 0.26;
  const rays = 15;
  const sunR = U * 0.34;
  g.save();
  g.strokeStyle = goldGrad(scx - sunR, scy - sunR, scx + sunR, scy + sunR, sheen);
  g.lineWidth = Math.max(1.5, U * 0.003);
  g.globalAlpha = 0.55;
  for (let i = 0; i < rays; i++) {
    const a = Math.PI + (i / (rays - 1)) * Math.PI;
    g.beginPath();
    g.moveTo(scx + Math.cos(a) * U * 0.04, scy + Math.sin(a) * U * 0.04);
    g.lineTo(scx + Math.cos(a) * sunR, scy + Math.sin(a) * sunR);
    g.stroke();
  }
  g.restore();

  // Stepped double-line Art Deco geometric border
  const step = Math.round(U * 0.038);
  const borderPts = [
    [m + step, m], [W - m - step, m], [W - m - step, m + step], [W - m, m + step],
    [W - m, H - m - step], [W - m - step, H - m - step], [W - m - step, H - m],
    [m + step, H - m], [m + step, H - m - step], [m, H - m - step],
    [m, m + step], [m + step, m + step], [m + step, m],
  ];
  const drawU = clamp(0.45 + 0.55 * eo(seg(t, 0, Math.min(0.95, DUR * 0.4))));
  const [bPart] = truncPoly(borderPts, drawU);
  g.strokeStyle = goldGrad(m, m, W - m, H - m, sheen);
  g.lineWidth = Math.max(2.6, U * 0.005);
  strokePoly(g, bPart);

  // Inner hairline rectangle
  g.strokeStyle = rgba(P.accent, 0.55);
  g.lineWidth = 1.2;
  g.strokeRect(m + step * 0.45, m + step * 0.45, W - (m + step * 0.45) * 2, H - (m + step * 0.45) * 2);

  // Glowing marquee corner bulbs
  const bulbCoords = [
    [m + step * 0.5, m + step * 0.5],
    [W - m - step * 0.5, m + step * 0.5],
    [m + step * 0.5, H - m - step * 0.5],
    [W - m - step * 0.5, H - m - step * 0.5],
  ];
  for (let i = 0; i < bulbCoords.length; i++) {
    const [bx, by] = bulbCoords[i];
    const pulse = 0.72 + 0.28 * Math.sin(t * 5.0 + i * 1.5);
    g.save();
    g.shadowColor = rgba(P.accent2, 0.9);
    g.shadowBlur = U * 0.025 * pulse;
    g.fillStyle = '#fffaf0';
    g.beginPath();
    g.arc(bx, by, Math.max(3.5, U * 0.008) * pulse, 0, TAU);
    g.fill();
    g.restore();
  }

  // Stepped diamond ornament above title
  const dY = H * 0.28;
  const dR = U * 0.028;
  g.fillStyle = goldGrad(scx - dR, dY - dR, scx + dR, dY + dR, sheen);
  g.beginPath();
  g.moveTo(scx, dY - dR); g.lineTo(scx + dR, dY); g.lineTo(scx, dY + dR); g.lineTo(scx - dR, dY);
  g.closePath();
  g.fill();

  // Centered Deco Title
  const serif = '"Didot", "Bodoni MT", Georgia, "Times New Roman", serif';
  const titleSize = Math.max(28, Math.round(U * 0.082));
  g.font = `700 ${titleSize}px ${serif}`;
  g.textAlign = 'center';
  g.textBaseline = 'top';
  const maxW = W - (m + step) * 2.2;
  const tLines = wrapText(g, cfg.title.toUpperCase(), maxW, 3);
  let y = dY + U * 0.055;
  const tGrad = goldGrad(m, y, W - m, y + titleSize * 2, sheen);
  for (const tl of tLines) {
    g.fillStyle = tGrad;
    g.fillText(tl, W * 0.5, y);
    y += titleSize * 1.18;
  }

  // Ornamental gold rule
  y += U * 0.02;
  const ruleW = maxW * 0.65 * clamp(0.35 + 0.65 * eo(seg(t, 0.1, Math.min(0.9, DUR * 0.38))));
  g.strokeStyle = tGrad;
  g.lineWidth = Math.max(2, U * 0.0035);
  g.beginPath();
  g.moveTo(W * 0.5 - ruleW * 0.5, y);
  g.lineTo(W * 0.5 + ruleW * 0.5, y);
  g.stroke();
  y += U * 0.045;

  // Subtitle / lines in warm ivory
  const lineSize = Math.max(15, Math.round(U * 0.034));
  g.font = `500 ${lineSize}px ${serif}`;
  const lines = cfg.lines || [];
  const span = Math.max(0.24, (DUR * 0.68) / Math.max(1, lines.length));
  for (let i = 0; i < lines.length; i++) {
    const k = eo(seg(t, 0.15 + i * span * 0.65, 0.15 + i * span * 0.65 + 0.42));
    const vis = i === 0 ? 0.4 + 0.6 * k : k;
    if (vis <= 0.01) continue;
    g.save();
    g.globalAlpha = vis;
    g.fillStyle = P.fg;
    for (const wl of wrapText(g, lines[i], maxW, 2)) {
      if (y + lineSize > H - m - step - U * 0.02) break;
      g.fillText(wl, W * 0.5, y);
      y += lineSize * 1.42;
    }
    y += lineSize * 0.22;
    g.restore();
  }
}
""",
    },
}
