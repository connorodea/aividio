"""HTML5 Canvas `SceneSpec` builders and thin render orchestrators over `video_studio.graphics.render`.

Replaces the removed PIL `film_renderer.py`: every film video, full-res reference frame, 1280x720 thumbnail,
and side-by-side style-comparison panel renders through the single sandboxed Chromium runtime
(`video_studio.graphics.render.render_scene`). Audio muxing and side-by-side tiling reuse `video_studio.render._ffmpeg`
and `video_studio.render._run`.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from video_studio import film_sfx, render, style_bible
from video_studio.director.models import StyleBible
from video_studio.film import FilmScene, FilmThumbnailConcept, default_test_scenes
from video_studio.film_styles import AnimationStyle, get_style, normalize_style_id
from video_studio.graphics.render import render_scene
from video_studio.graphics.scene import MAX_DURATION_S, SceneSpec

ProgressFn = Callable[[float, str], None]

_FILM_CANVAS_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  html, body { margin: 0; padding: 0; overflow: hidden; background: #000; }
  canvas { display: block; width: 100vw; height: 100vh; }
</style>
</head>
<body>
<canvas id="stage"></canvas>
<script>
(() => {
  const SPEC = __FILM_SPEC_JSON__;
  const canvas = document.getElementById("stage");
  const W = SPEC.width;
  const H = SPEC.height;
  canvas.width = W;
  canvas.height = H;
  const ctx = canvas.getContext("2d");

  const pal = SPEC.palette; // [bg, surface, primary, accent, ink]
  const hints = SPEC.render_hints || {};
  const scenes = SPEC.scenes || [];
  const totalS = Math.max(0.25, SPEC.total_s || 1.0);
  const letterbox = Math.max(0, Math.min(Math.floor(H * 0.16), SPEC.letterbox_px || 0));
  const hudLabel = SPEC.hud_counter || "DAY";
  const badge = SPEC.style_badge || "";

  // Build cumulative scene intervals.
  const timeline = [];
  let cursor = 0;
  for (const sc of scenes) {
    const dur = Math.max(0.2, Number(sc.duration_s || 2.0));
    timeline.push({ start: cursor, end: cursor + dur, dur, sc });
    cursor += dur;
  }

  function hashStr(s) {
    let h = 2166136261;
    for (let i = 0; i < s.length; i++) {
      h ^= s.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0);
  }

  function drawBackground(t, sc) {
    ctx.fillStyle = pal[0];
    ctx.fillRect(0, 0, W, H);

    const pat = hints.background_pattern || "flat";
    ctx.save();
    if (pat === "blueprint_grid" || pat === "pixel_grid") {
      const step = Number(hints.grid_spacing_px || (hints.pixel_scale ? hints.pixel_scale * 8 : 48));
      ctx.strokeStyle = pal[1];
      ctx.lineWidth = 1;
      for (let x = 0; x < W; x += step) {
        ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, H); ctx.stroke();
      }
      for (let y = 0; y < H; y += step) {
        ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke();
      }
    } else if (pat === "layered_hills" || pat === "diorama_stage" || pat === "aurora_blobs") {
      ctx.fillStyle = pal[1];
      ctx.globalAlpha = 0.45;
      ctx.beginPath();
      ctx.moveTo(0, H);
      for (let x = 0; x <= W; x += W / 10) {
        const y = H * 0.62 + Math.sin(x * 0.005 + t * 0.4) * H * 0.06;
        ctx.lineTo(x, y);
      }
      ctx.lineTo(W, H);
      ctx.closePath();
      ctx.fill();
    } else if (pat === "woodcut_hatch" || pat === "comic_halftone") {
      ctx.strokeStyle = pal[1];
      ctx.globalAlpha = 0.25;
      ctx.lineWidth = 2;
      for (let i = -H; i < W + H; i += 28) {
        ctx.beginPath(); ctx.moveTo(i, 0); ctx.lineTo(i + H * 0.6, H); ctx.stroke();
      }
    } else if (pat === "lantern_glow" || pat === "wash_mist" || pat === "stained_mosaic") {
      const g = ctx.createRadialGradient(W * 0.5, H * 0.48, W * 0.04, W * 0.5, H * 0.48, W * 0.55);
      g.addColorStop(0, pal[1]);
      g.addColorStop(1, pal[0]);
      ctx.fillStyle = g;
      ctx.fillRect(0, 0, W, H);
    }

    // Parallax skyline blocks for montage/motion scenes.
    if (sc.kind === "montage" || sc.camera === "parallax_scroll") {
      const scroll = (t * 95) % (W * 0.5);
      ctx.fillStyle = pal[1];
      ctx.globalAlpha = 0.55;
      for (let i = -1; i < 12; i++) {
        const bx = i * (W * 0.14) - scroll;
        const bh = H * (0.14 + ((i * 37) % 10) * 0.025);
        ctx.fillRect(bx, H * 0.74 - bh, W * 0.1, bh);
      }
    }
    ctx.restore();

    // Practical lamp glow.
    const lampX = W * 0.72;
    const lampY = H * 0.34;
    const glow = ctx.createRadialGradient(lampX, lampY, 6, lampX, lampY, Math.min(W, H) * 0.36);
    glow.addColorStop(0, pal[3] + "66");
    glow.addColorStop(1, pal[0] + "00");
    ctx.fillStyle = glow;
    ctx.fillRect(0, 0, W, H);

    // Stage floor line.
    const floorY = H * 0.74;
    ctx.strokeStyle = pal[4];
    ctx.globalAlpha = 0.45;
    ctx.lineWidth = Math.max(2, Number(hints.stroke_px || 2));
    ctx.beginPath();
    ctx.moveTo(W * 0.06, floorY);
    ctx.lineTo(W * 0.94, floorY);
    ctx.stroke();
    ctx.globalAlpha = 1.0;
  }

  function drawCharacter(x, floorY, scale, color, isShadow, localT) {
    const bounce = Math.abs(Math.sin(localT * 5.0)) * 10 * scale;
    const headR = 28 * scale;
    const bodyH = 68 * scale;
    const footY = floorY - bounce;
    const hipY = footY - 34 * scale;
    const shoulderY = hipY - bodyH;
    const headY = shoulderY - headR - 4 * scale;

    ctx.save();
    ctx.strokeStyle = isShadow ? pal[3] : pal[4];
    ctx.fillStyle = isShadow ? "#08090d" : color;
    ctx.lineWidth = Math.max(2, 3 * scale);

    // Legs.
    const stride = Math.sin(localT * 6.0) * 18 * scale;
    ctx.beginPath();
    ctx.moveTo(x, hipY); ctx.lineTo(x - stride, footY);
    ctx.moveTo(x, hipY); ctx.lineTo(x + stride, footY);
    ctx.stroke();

    // Torso.
    ctx.beginPath();
    ctx.roundRect(x - 16 * scale, shoulderY, 32 * scale, bodyH, 12 * scale);
    ctx.fill();
    ctx.stroke();

    // Head.
    ctx.beginPath();
    ctx.arc(x, headY, headR, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();

    // Eyes & expressive brows.
    ctx.fillStyle = isShadow ? pal[3] : pal[0];
    ctx.beginPath();
    ctx.arc(x - 8 * scale, headY - 2 * scale, 3.5 * scale, 0, Math.PI * 2);
    ctx.arc(x + 8 * scale, headY - 2 * scale, 3.5 * scale, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  function drawProp(x, floorY, scale, label, localT) {
    const pulse = 1 + 0.08 * Math.sin(localT * 4.5);
    ctx.save();
    const glow = ctx.createRadialGradient(x, floorY - 24 * scale, 4, x, floorY - 24 * scale, 64 * scale * pulse);
    glow.addColorStop(0, pal[3] + "aa");
    glow.addColorStop(1, pal[3] + "00");
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.arc(x, floorY - 24 * scale, 64 * scale * pulse, 0, Math.PI * 2);
    ctx.fill();

    ctx.fillStyle = pal[3];
    ctx.strokeStyle = pal[4];
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.roundRect(x - 16 * scale, floorY - 46 * scale, 32 * scale, 44 * scale, 8 * scale);
    ctx.fill();
    ctx.stroke();
    if (label) {
      ctx.fillStyle = pal[4];
      ctx.font = `600 ${Math.round(16 * scale)}px system-ui, sans-serif`;
      ctx.textAlign = "center";
      ctx.fillText(label.toUpperCase(), x, floorY + 24 * scale);
    }
    ctx.restore();
  }

  function drawTitleCard(sc, frac) {
    ctx.fillStyle = pal[0];
    ctx.fillRect(0, 0, W, H);
    const title = String(sc.narrator_text || SPEC.title || "FILM").toUpperCase();
    const shown = Math.max(1, Math.min(title.length, Math.ceil(title.length * Math.min(1, frac * 2.2))));
    const text = title.slice(0, shown);

    ctx.save();
    ctx.fillStyle = pal[4];
    ctx.font = `700 ${Math.round(Math.min(W * 0.075, H * 0.13))}px system-ui, sans-serif`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(text, W * 0.5, H * 0.46);

    // Wavy accent underline.
    const tw = Math.min(W * 0.62, Math.max(140, ctx.measureText(text).width));
    ctx.strokeStyle = pal[3];
    ctx.lineWidth = Math.max(3, Math.round(H * 0.006));
    ctx.beginPath();
    const x0 = W * 0.5 - tw * 0.5;
    const uy = H * 0.54;
    for (let x = 0; x <= tw; x += 12) {
      const y = uy + Math.sin(x * 0.08 + frac * 6.0) * 5;
      if (x === 0) ctx.moveTo(x0 + x, y); else ctx.lineTo(x0 + x, y);
    }
    ctx.stroke();

    if (sc.dialogue_text && frac > 0.35) {
      ctx.fillStyle = pal[2];
      ctx.font = `500 ${Math.round(Math.min(W * 0.032, H * 0.055))}px system-ui, sans-serif`;
      ctx.fillText(sc.dialogue_text, W * 0.5, H * 0.64);
    }
    ctx.restore();
  }

  function drawSceneAt(t) {
    const clamped = Math.max(0, Math.min(totalS - 1e-4, t));
    let entry = timeline[0];
    for (const item of timeline) {
      if (clamped >= item.start && clamped <= item.end) { entry = item; break; }
    }
    const sc = entry ? entry.sc : { kind: "calm", narrator_text: SPEC.title || "" };
    const localT = entry ? Math.max(0, clamped - entry.start) : clamped;
    const frac = entry ? Math.min(1, localT / Math.max(0.01, entry.dur)) : 0;

    if (sc.kind === "title_card") {
      drawTitleCard(sc, frac);
    } else {
      ctx.save();
      if (sc.camera === "slow_push_in" || sc.camera === "push_in") {
        const z = 1 + 0.08 * frac;
        ctx.translate(W * 0.5, H * 0.5); ctx.scale(z, z); ctx.translate(-W * 0.5, -H * 0.5);
      } else if (sc.kind === "closeup" || sc.camera === "hard_cut_closeup") {
        ctx.translate(W * 0.5, H * 0.55); ctx.scale(1.22, 1.22); ctx.translate(-W * 0.5, -H * 0.55);
      }

      drawBackground(clamped, sc);
      const scale = Math.min(W / 1280, H / 720);
      const floorY = H * 0.74;
      const heroX = W * (0.34 + 0.16 * frac);
      drawCharacter(heroX, floorY, scale, pal[2], false, localT);
      if (sc.has_shadow) {
        drawCharacter(W * 0.66 - 0.05 * W * frac, floorY, scale * 1.15, "#000000", true, localT + 0.6);
      }
      if (sc.prop_label) {
        drawProp(W * 0.52, floorY, scale, sc.prop_label, localT);
      }
      if (sc.impact_flash && localT < 0.18) {
        ctx.fillStyle = `rgba(255,255,255,${(1 - localT / 0.18) * 0.35})`;
        ctx.fillRect(0, 0, W, H);
      }
      ctx.restore();

      // On-screen narrator / dialogue text.
      if (sc.narrator_text) {
        ctx.save();
        ctx.fillStyle = SPEC.narrator_color || pal[4];
        ctx.font = `700 ${Math.round(Math.min(W * 0.036, H * 0.06))}px system-ui, sans-serif`;
        ctx.textAlign = "center";
        ctx.fillText(sc.narrator_text, W * 0.5, letterbox + Math.round(H * 0.095));
        ctx.restore();
      }
      if (sc.dialogue_text) {
        ctx.save();
        ctx.fillStyle = SPEC.dialogue_color || pal[3];
        ctx.font = `600 ${Math.round(Math.min(W * 0.028, H * 0.048))}px system-ui, sans-serif`;
        ctx.textAlign = "center";
        ctx.fillText(sc.dialogue_text, W * 0.5, H - letterbox - Math.round(H * 0.075));
        ctx.restore();
      }
      // HUD day counter & pop badge.
      if (sc.hud_day !== null && sc.hud_day !== undefined) {
        ctx.save();
        ctx.fillStyle = pal[1] + "dd";
        ctx.strokeStyle = pal[2];
        ctx.lineWidth = 2;
        const bw = Math.round(W * 0.14);
        const bh = Math.round(H * 0.07);
        const bx = Math.round(W * 0.04);
        const by = letterbox + Math.round(H * 0.04);
        ctx.beginPath(); ctx.roundRect(bx, by, bw, bh, 8); ctx.fill(); ctx.stroke();
        ctx.fillStyle = pal[4];
        ctx.font = `700 ${Math.round(bh * 0.48)}px system-ui, sans-serif`;
        ctx.textAlign = "center"; ctx.textBaseline = "middle";
        ctx.fillText(`${hudLabel} ${sc.hud_day}`, bx + bw * 0.5, by + bh * 0.52);
        ctx.restore();
      }
      if (sc.hud_pop) {
        ctx.save();
        ctx.fillStyle = pal[3];
        ctx.font = `800 ${Math.round(H * 0.055)}px system-ui, sans-serif`;
        ctx.textAlign = "right";
        ctx.fillText(String(sc.hud_pop), W * 0.94, letterbox + Math.round(H * 0.10));
        ctx.restore();
      }
    }

    // Letterbox bars.
    if (letterbox > 0) {
      ctx.fillStyle = "#000000";
      ctx.fillRect(0, 0, W, letterbox);
      ctx.fillRect(0, H - letterbox, W, letterbox);
    }

    // Optional style comparison badge.
    if (badge) {
      ctx.save();
      ctx.fillStyle = "rgba(0,0,0,0.72)";
      ctx.fillRect(14, H - 44, Math.min(W - 28, badge.length * 12 + 24), 30);
      ctx.fillStyle = "#ffffff";
      ctx.font = "700 16px system-ui, sans-serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(badge, 24, H - 29);
      ctx.restore();
    }
  }

  const fixedT = SPEC.single_frame_s;
  window.__vsSeek = (t) => {
    drawSceneAt(fixedT !== null && fixedT !== undefined ? Number(fixedT) : Number(t || 0));
  };
  window.__vsSeek(0);
})();
</script>
</body>
</html>
"""

_THUMBNAIL_CANVAS_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  html, body { margin: 0; padding: 0; overflow: hidden; background: #000; }
  canvas { display: block; width: 100vw; height: 100vh; }
</style>
</head>
<body>
<canvas id="thumb"></canvas>
<script>
(() => {
  const SPEC = __THUMB_SPEC_JSON__;
  const canvas = document.getElementById("thumb");
  const W = SPEC.width;
  const H = SPEC.height;
  canvas.width = W;
  canvas.height = H;
  const ctx = canvas.getContext("2d");
  const pal = SPEC.palette;

  function draw() {
    const g = ctx.createLinearGradient(0, 0, W, H);
    g.addColorStop(0, pal[0]);
    g.addColorStop(1, pal[1]);
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, W, H);

    // Dramatic radial glow.
    const rg = ctx.createRadialGradient(W * 0.72, H * 0.45, 20, W * 0.72, H * 0.45, W * 0.42);
    rg.addColorStop(0, pal[3] + "aa");
    rg.addColorStop(1, pal[0] + "00");
    ctx.fillStyle = rg;
    ctx.fillRect(0, 0, W, H);

    // Stylized silhouette motif.
    ctx.fillStyle = pal[2];
    ctx.strokeStyle = pal[4];
    ctx.lineWidth = 6;
    ctx.beginPath();
    ctx.arc(W * 0.74, H * 0.42, 92, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();

    ctx.fillStyle = pal[0];
    ctx.beginPath();
    ctx.arc(W * 0.72, H * 0.41, 10, 0, Math.PI * 2);
    ctx.arc(W * 0.76, H * 0.41, 10, 0, Math.PI * 2);
    ctx.fill();

    // Bold <= 3-word headline.
    const headline = String(SPEC.text || "DAY ONE").toUpperCase();
    ctx.fillStyle = pal[4];
    ctx.font = "900 108px system-ui, sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillText(headline, 72, H * 0.46, W * 0.56);

    ctx.fillStyle = pal[3];
    ctx.fillRect(72, H * 0.58, 220, 14);

    ctx.fillStyle = pal[4] + "cc";
    ctx.font = "600 28px system-ui, sans-serif";
    ctx.fillText(String(SPEC.style_name || ""), 72, H * 0.86);
  }

  window.__vsSeek = () => draw();
  draw();
})();
</script>
</body>
</html>
"""


def _resolved_palette(style: AnimationStyle, bible: StyleBible) -> list[str]:
    if bible.style_id == style.id:
        return list(style.palette)
    return list(style.palette)


def _even(n: int) -> int:
    return n if n % 2 == 0 else n + 1


def build_film_scene_spec(
    scenes: Sequence[FilmScene],
    *,
    style_id: str,
    style_bible_in: dict[str, Any] | StyleBible | None = None,
    width: int | None = None,
    height: int | None = None,
    fps: int | None = None,
    title: str = "",
    style_badge: str = "",
    single_frame_s: float | None = None,
) -> SceneSpec:
    """Build a deterministic HTML5 Canvas `SceneSpec` for `graphics.render.render_scene`."""
    style = get_style(style_id)
    bible = style_bible.parse_style_bible(style_bible_in)
    w = _even(width or bible.width)
    h = _even(height or bible.height)
    rate = fps or bible.fps
    total_s = max(0.25, round(sum(s.duration_s for s in scenes), 3))

    payload = {
        "width": w,
        "height": h,
        "fps": rate,
        "total_s": total_s,
        "title": title,
        "style_id": style.id,
        "style_name": style.name,
        "style_badge": style_badge,
        "palette": _resolved_palette(style, bible),
        "render_hints": dict(style.render_hints),
        "letterbox_px": bible.letterbox_px,
        "hud_counter": bible.hud_counter,
        "narrator_color": bible.narrator_color,
        "dialogue_color": bible.dialogue_color,
        "single_frame_s": single_frame_s,
        "scenes": [s.model_dump(mode="json") for s in scenes],
    }
    html = _FILM_CANVAS_HTML.replace("__FILM_SPEC_JSON__", json.dumps(payload, separators=(",", ":")))
    duration_s = (1.0 / rate) if single_frame_s is not None else min(total_s, MAX_DURATION_S)
    return SceneSpec(html=html, width=w, height=h, fps=rate, duration_s=duration_s)


def build_thumbnail_scene_spec(
    title: str,
    concept: FilmThumbnailConcept,
    *,
    style_id: str,
    style_bible_in: dict[str, Any] | StyleBible | None = None,
) -> SceneSpec:
    """Build a 1280x720 1-frame `SceneSpec` for thumbnail rendering via `graphics.render.render_scene`."""
    style = get_style(style_id)
    bible = style_bible.parse_style_bible(style_bible_in)
    words = concept.text.strip().split()[:3]
    payload = {
        "width": 1280,
        "height": 720,
        "title": title,
        "text": " ".join(words) or "DAY ONE",
        "visual": concept.visual,
        "style_name": style.name,
        "palette": _resolved_palette(style, bible),
    }
    html = _THUMBNAIL_CANVAS_HTML.replace("__THUMB_SPEC_JSON__", json.dumps(payload, separators=(",", ":")))
    return SceneSpec(html=html, width=1280, height=720, fps=1, duration_s=1.0)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def render_reference_frame(
    scenes: Sequence[FilmScene],
    *,
    style_id: str,
    style_bible_in: dict[str, Any] | StyleBible | None,
    out_png: Path,
    scene_index: int = 0,
) -> dict[str, Any]:
    """Render one full-resolution reference test frame PNG via `graphics.render.render_scene`."""
    scene_list = list(scenes) or default_test_scenes(4.0)[:1]
    idx = max(0, min(len(scene_list) - 1, scene_index))
    offset_s = sum(s.duration_s for s in scene_list[:idx]) + scene_list[idx].duration_s * 0.5
    spec = build_film_scene_spec(
        scene_list,
        style_id=style_id,
        style_bible_in=style_bible_in,
        single_frame_s=offset_s,
    )
    res = render_scene(spec, out_png)
    return {
        "path": str(res.path),
        "width": res.width,
        "height": res.height,
        "sha256": _sha256_file(res.path),
        "renderer": "graphics.render.render_scene",
    }


def _mux_video_and_audio(video_mp4: Path, audio_wav: Path, out_mp4: Path) -> None:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        render._ffmpeg(),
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
        "192k",
        "-shortest",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    render._run(cmd, timeout=180)


def render_film(
    scenes: Sequence[FilmScene],
    *,
    style_id: str,
    style_bible_in: dict[str, Any] | StyleBible | None,
    out_mp4: Path,
    work_dir: Path,
    title: str = "",
    on_progress: ProgressFn | None = None,
) -> dict[str, Any]:
    """Render a full animated film through `graphics.render.render_scene` and mux procedural SFX."""
    scene_list = list(scenes) or default_test_scenes(6.0, title=title or "FILM")
    canonical = normalize_style_id(style_id)
    bible = style_bible.parse_style_bible(style_bible_in)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    if on_progress:
        on_progress(0.1, "building procedural SFX track")
    sfx_wav = work_dir / "soundtrack.wav"
    sfx_info = film_sfx.build_film_soundtrack([s.model_dump(mode="json") for s in scene_list], sfx_wav)

    if on_progress:
        on_progress(0.25, "rendering scene video via graphics.render")
    silent_mp4 = work_dir / "video_silent.mp4"
    spec = build_film_scene_spec(
        scene_list,
        style_id=canonical,
        style_bible_in=bible,
        title=title,
    )
    v_res = render_scene(spec, silent_mp4)

    if on_progress:
        on_progress(0.75, "muxing video with procedural SFX")
    _mux_video_and_audio(v_res.path, sfx_wav, out_mp4)

    # Also write a full-resolution preview frame next to output.mp4 for downstream reuse.
    preview_png = out_mp4.parent / "preview.png"
    render_reference_frame(scene_list, style_id=canonical, style_bible_in=bible, out_png=preview_png)

    if on_progress:
        on_progress(1.0, "render complete")

    return {
        "output": str(out_mp4),
        "output_sha256": _sha256_file(out_mp4),
        "sfx_path": str(sfx_wav),
        "sfx_sha256": _sha256_file(sfx_wav),
        "preview_png": str(preview_png),
        "style_id": canonical,
        "width": v_res.width,
        "height": v_res.height,
        "fps": v_res.fps,
        "frames": v_res.frames,
        "duration_ms": int(round(sum(s.duration_s for s in scene_list) * 1000)),
        "size_bytes": out_mp4.stat().st_size,
        "sfx": sfx_info,
        "renderer": "graphics.render.render_scene",
    }


def render_thumbnails(
    title: str,
    style_id: str,
    style_bible_in: dict[str, Any] | StyleBible | None,
    concepts: Sequence[FilmThumbnailConcept],
    out_dir: Path,
) -> list[dict[str, Any]]:
    """Render 3 1280x720 thumbnails via `graphics.render.render_scene`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    for idx, concept in enumerate(list(concepts)[:3], start=1):
        fname = f"thumbnail-{idx}.png"
        dest = out_dir / fname
        spec = build_thumbnail_scene_spec(title, concept, style_id=style_id, style_bible_in=style_bible_in)
        res = render_scene(spec, dest)
        results.append(
            {
                "index": idx,
                "file": fname,
                "path": str(res.path),
                "sha256": _sha256_file(res.path),
                "width": res.width,
                "height": res.height,
                "text": concept.text,
                "visual": concept.visual,
                "renderer": "graphics.render.render_scene",
            }
        )
    return results


def render_style_comparison(
    style_ids: Sequence[str],
    *,
    duration_s: float,
    out_mp4: Path,
    work_dir: Path,
    style_bible_in: dict[str, Any] | StyleBible | None = None,
    title: str = "STYLE TEST",
    on_progress: ProgressFn | None = None,
) -> dict[str, Any]:
    """Render the same sequence in N styles via `graphics.render.render_scene` and tile side-by-side."""
    canonical = [normalize_style_id(s) for s in style_ids]
    bible = style_bible.parse_style_bible(style_bible_in)
    scenes = default_test_scenes(duration_s=duration_s, title=title)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    panel_w = _even(max(320, min(640, bible.width // 2)))
    panel_h = _even(max(180, min(360, bible.height // 2)))
    panel_paths: list[Path] = []
    for idx, sid in enumerate(canonical, start=1):
        if on_progress:
            on_progress(0.1 + 0.65 * (idx - 1) / max(1, len(canonical)), f"rendering {sid}")
        st = get_style(sid)
        panel_mp4 = out_mp4.parent / f"style-{idx}.mp4"
        spec = build_film_scene_spec(
            scenes,
            style_id=sid,
            style_bible_in=bible,
            width=panel_w,
            height=panel_h,
            fps=bible.fps,
            title=title,
            style_badge=f"{idx}. {st.name}",
        )
        render_scene(spec, panel_mp4)
        panel_paths.append(panel_mp4)

    sfx_wav = work_dir / "style_test_sfx.wav"
    sfx_info = film_sfx.build_film_soundtrack([s.model_dump(mode="json") for s in scenes], sfx_wav)

    if on_progress:
        on_progress(0.82, "compositing side-by-side grid")
    if len(panel_paths) == 1:
        _mux_video_and_audio(panel_paths[0], sfx_wav, out_mp4)
        grid_w, grid_h = panel_w, panel_h
    else:
        cols = min(3, len(panel_paths))
        rows = math.ceil(len(panel_paths) / cols)
        grid_w, grid_h = panel_w * cols, panel_h * rows
        inputs: list[str] = []
        for p in panel_paths:
            inputs.extend(["-i", str(p)])
        inputs.extend(["-i", str(sfx_wav)])

        if rows == 1:
            fc = "".join(f"[{i}:v]" for i in range(len(panel_paths))) + f"hstack=inputs={len(panel_paths)}[v]"
        else:
            # Pad missing grid cells with black color frames for clean xstack.
            total_cells = cols * rows
            filter_parts: list[str] = []
            for extra in range(len(panel_paths), total_cells):
                filter_parts.append(f"color=c=black:s={panel_w}x{panel_h}:r={bible.fps}:d={duration_s}[pad{extra}]")
            labels = [f"[{i}:v]" for i in range(len(panel_paths))] + [
                f"[pad{e}]" for e in range(len(panel_paths), total_cells)
            ]
            layout = "|".join(f"{(i % cols) * panel_w}_{(i // cols) * panel_h}" for i in range(total_cells))
            filter_parts.append(f"{''.join(labels)}xstack=inputs={total_cells}:layout={layout}[v]")
            fc = ";".join(filter_parts)

        cmd = [
            render._ffmpeg(),
            "-y",
            *inputs,
            "-filter_complex",
            fc,
            "-map",
            "[v]",
            "-map",
            f"{len(panel_paths)}:a:0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "veryfast",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ]
        render._run(cmd, timeout=240)

    if on_progress:
        on_progress(1.0, "style comparison complete")
    return {
        "styles": canonical,
        "output": str(out_mp4),
        "width": grid_w,
        "height": grid_h,
        "fps": bible.fps,
        "duration_s": round(duration_s, 2),
        "sfx": sfx_info,
        "renderer": "graphics.render.render_scene",
    }
