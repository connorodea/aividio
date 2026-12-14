"""Sandboxed motion-graphics scene compiler and renderer (NEVER Remotion).

Owner rule: we build our own sandboxed HTML5-Canvas / SVG / creative-spec motion renderer and NEVER use
Remotion (paid company license). Every director-written scene script is statically audited before execution:
  - Remotion imports or APIs are rejected immediately.
  - Network APIs (`fetch`, `XMLHttpRequest`, `WebSocket`, `http://`, `https://`), `eval`, `Function`,
    `child_process`, and filesystem APIs are rejected.
  - Headless Chromium documents are wrapped with a strict no-network Content-Security-Policy
    (`default-src 'none'; connect-src 'none'; ...`) and bounded via `proc.run_bounded(timeout=..., cpu_limit=True)`.
  - Ops lesson (j): when the work directory lives on an external/USB volume (`/Volumes/...`), Chromium
    staging and temporary frames are written to local SSD (`VS_AGENTIC_DIRECTOR_LOCAL_TMP_DIR` or
    `tempfile.gettempdir()`) to prevent USB-drive Chromium hangs, then copied back to the output directory.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from video_studio import proc
from video_studio.agentic_director.models import StoryboardScene, StyleFrame

# Owner policy: NEVER Remotion.
_REMOTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bremotion\b", re.IGNORECASE),
    re.compile(r"@remotion/", re.IGNORECASE),
    re.compile(r"\bAbsoluteFill\b"),
    re.compile(r"\buseCurrentFrame\b"),
    re.compile(r"\buseVideoConfig\b"),
)

# No network / no escape inside director-generated motion-graphics code.
_FORBIDDEN_CODE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("network fetch()", re.compile(r"\bfetch\s*\(")),
    ("XMLHttpRequest", re.compile(r"\bXMLHttpRequest\b")),
    ("WebSocket", re.compile(r"\bWebSocket\b")),
    ("EventSource", re.compile(r"\bEventSource\b")),
    ("sendBeacon", re.compile(r"\bsendBeacon\b")),
    ("external URL", re.compile(r"https?://", re.IGNORECASE)),
    ("dynamic import()", re.compile(r"\bimport\s*\(")),
    ("eval()", re.compile(r"\beval\s*\(")),
    ("Function constructor", re.compile(r"\bnew\s+Function\b")),
    ("Node child_process", re.compile(r"\bchild_process\b")),
    ("Node fs module", re.compile(r"""require\s*\(\s*['"]fs['"]\s*\)""")),
)

SANDBOX_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data:; connect-src 'none'; worker-src 'none'; child-src 'none'; "
    "frame-src 'none'; object-src 'none'; form-action 'none'"
)


class MotionSandboxError(ValueError):
    """Raised when director motion-graphics code violates sandbox or licensing rules."""


@dataclass(frozen=True)
class MotionRenderArtifact:
    scene_id: str
    clip_path: Path
    review_frames: list[Path]
    staging_dir: Path
    used_local_ssd_staging: bool
    renderer_kind: str  # "html_canvas_chromium" | "canvas_code_cpu"
    html_bundle_path: Path | None = None


def validate_motion_code(code: str) -> None:
    """Enforce no-Remotion and no-network/no-escape sandbox rules on director-generated motion code."""
    if not code or not code.strip():
        raise MotionSandboxError("motion-graphics scene code cannot be empty")
    if len(code) > 64_000:
        raise MotionSandboxError("motion-graphics scene code exceeds 64 KB safety limit")
    for pat in _REMOTION_PATTERNS:
        if pat.search(code):
            raise MotionSandboxError(
                "Remotion is forbidden by owner license policy; "
                "write HTML5 Canvas / SVG / graphics creative_spec code instead."
            )
    for label, pat in _FORBIDDEN_CODE_PATTERNS:
        if pat.search(code):
            raise MotionSandboxError(f"Motion-graphics sandbox violation: {label} is forbidden (offline, no-network).")


def is_external_volume(path: Path) -> bool:
    """True when `path` resides on a mounted external/USB volume (e.g. macOS `/Volumes/...`)."""
    resolved = str(path.resolve())
    return resolved.startswith("/Volumes/") or resolved.startswith("/media/") or resolved.startswith("/mnt/")


def resolve_local_staging_dir(output_dir: Path, configured_tmp: Path | None = None) -> tuple[Path, bool]:
    """Return `(staging_dir, used_local_ssd)` — ops lesson (j): stage headless Chrome & temp files on local SSD."""
    if configured_tmp is not None:
        base = configured_tmp
        base.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="vs-director-stage-", dir=base)), True
    if is_external_volume(output_dir):
        local_root = Path(tempfile.gettempdir())
        return Path(tempfile.mkdtemp(prefix="vs-director-stage-", dir=local_root)), True
    stage = output_dir / ".staging"
    stage.mkdir(parents=True, exist_ok=True)
    return stage, False


def build_sandboxed_html(
    scene_code: str,
    *,
    params: dict[str, Any],
    width: int,
    height: int,
    fps: int,
) -> str:
    """Wrap validated director canvas JS in a deterministic, zero-network HTML5 Canvas document."""
    validate_motion_code(scene_code)
    params_json = json.dumps(params, sort_keys=True).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta http-equiv="Content-Security-Policy" content="{SANDBOX_CSP}" />
  <style>
    html, body {{ margin: 0; padding: 0; overflow: hidden; background: #0B0E14; }}
    canvas {{ display: block; width: {width}px; height: {height}px; }}
  </style>
</head>
<body>
  <canvas id="stage" width="{width}" height="{height}"></canvas>
  <script>
    "use strict";
    window.__VS_PARAMS__ = {params_json};
    window.__VS_FPS__ = {int(fps)};
    window.__VS_WIDTH__ = {int(width)};
    window.__VS_HEIGHT__ = {int(height)};
    const canvas = document.getElementById("stage");
    const ctx = canvas.getContext("2d");
    {scene_code}
    window.__vsRenderFrame = function(frameIdx) {{
      const t = frameIdx / window.__VS_FPS__;
      if (typeof renderScene === "function") {{
        renderScene(ctx, t, frameIdx, window.__VS_PARAMS__);
      }}
    }};
    window.__vsRenderFrame(0);
  </script>
</body>
</html>
"""


def _load_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for candidate in (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if os.path.isfile(candidate):
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                pass
    return ImageFont.load_default()


def _wrap_text(text: str, max_chars: int) -> list[str]:
    words = text.split()
    lines: list[str] = []
    cur: list[str] = []
    for w in words:
        trial = " ".join([*cur, w])
        if cur and len(trial) > max_chars:
            lines.append(" ".join(cur))
            cur = [w]
        else:
            cur.append(w)
    if cur:
        lines.append(" ".join(cur))
    return lines or [""]


def render_data_graphic_frame(
    scene: StoryboardScene,
    style_frame: StyleFrame,
    *,
    width: int,
    height: int,
    progress: float,
    out_path: Path,
    base_image: Path | None = None,
) -> Path:
    """Render one crisp code-drawn data-graphic or labelled AI-illustration frame (exact numbers,
    on-screen source line on every data scene, high-contrast dark pill AI-GENERATED badge when AI).
    """
    bg = style_frame.palette.get("bg", "#0B1120")
    panel = style_frame.palette.get("panel", "#1E293B")
    accent = style_frame.palette.get("accent", "#F59E0B")
    accent2 = style_frame.palette.get("accent2", "#38BDF8")
    ink = style_frame.palette.get("ink", "#F8FAFC")
    muted = style_frame.palette.get("muted", "#94A3B8")

    if base_image is not None and base_image.is_file():
        img = Image.open(base_image).convert("RGB").resize((width, height))
    else:
        img = Image.new("RGB", (width, height), bg)

    draw = ImageDraw.Draw(img, "RGBA")
    pad_x = max(48, int(width * 0.05))
    pad_y = max(42, int(height * 0.05))

    title_font = _load_font(max(24, int(min(width, height) * 0.044)))
    big_font = _load_font(max(44, int(min(width, height) * 0.11)))
    body_font = _load_font(max(18, int(min(width, height) * 0.025)))
    small_font = _load_font(max(14, int(min(width, height) * 0.019)))

    # Subtle scrim for readability over illustrations
    if base_image is not None:
        draw.rectangle([(0, 0), (width, int(height * 0.22))], fill=(11, 14, 20, 195))
        draw.rectangle([(0, int(height * 0.84)), (width, height)], fill=(11, 14, 20, 210))

    # Title bar (single or 2 short lines, never overlapping content)
    max_title_chars = 38 if width >= height else 22
    title_lines = _wrap_text(scene.title, max_title_chars)[:2]
    y_cursor = pad_y
    for line in title_lines:
        draw.text((pad_x, y_cursor), line, fill=ink, font=title_font)
        y_cursor += max(32, int(min(width, height) * 0.052))

    # Accent underline
    draw.rectangle([(pad_x, y_cursor + 4), (pad_x + int(width * 0.22), y_cursor + 10)], fill=accent)

    # Render data graphic body according to data_spec
    spec = scene.data_spec or {}
    chart_type = str(spec.get("chart_type") or ("counter" if scene.kind == "code_graphics" else "card"))
    eased = min(1.0, max(0.0, 1.0 - math.pow(1.0 - progress, 3)))

    content_top = y_cursor + 36
    content_bottom = height - pad_y - 72
    content_h = max(120, content_bottom - content_top)

    if scene.kind == "code_graphics":
        if chart_type == "bar":
            items = spec.get("items") or [
                {"label": "1789", "value": 65},
                {"label": "1913", "value": 435},
                {"label": "2026", "value": 435},
            ]
            max_val = max(float(it.get("value", 1)) for it in items) or 1.0
            row_h = max(44, int(content_h / max(1, len(items) + 1)))
            bar_left = pad_x + int(width * 0.22)
            bar_max_w = max(120, width - bar_left - pad_x - 120)
            for idx, item in enumerate(items[:6]):
                ry = content_top + idx * row_h + 12
                val = float(item.get("value", 0))
                bar_w = max(8, int(bar_max_w * (val / max_val) * eased))
                draw.text((pad_x, ry + 6), str(item.get("label", ""))[:18], fill=ink, font=body_font)
                draw.rounded_rectangle(
                    [(bar_left, ry), (bar_left + bar_max_w, ry + row_h - 16)],
                    radius=6,
                    fill=panel,
                )
                color = accent if idx == len(items) - 1 else accent2
                draw.rounded_rectangle(
                    [(bar_left, ry), (bar_left + bar_w, ry + row_h - 16)],
                    radius=6,
                    fill=color,
                )
                val_text = str(item.get("display") or f"{int(round(val * eased)):,}")
                draw.text((bar_left + bar_w + 14, ry + 6), val_text, fill=ink, font=body_font)
        elif chart_type == "map_dots":
            # Crisp grid/dot-unit chart (e.g. 1 dot = 10,000 people or seat count)
            total_dots = int(spec.get("total_dots", 40))
            highlight_dots = int(spec.get("highlight_dots", 12))
            cols = 10 if width >= height else 6
            rows = max(1, math.ceil(total_dots / cols))
            step_x = min(64, max(24, int((width - 2 * pad_x) / max(1, cols))))
            step_y = min(56, max(24, int((content_h - 40) / max(1, rows))))
            radius = max(6, min(step_x, step_y) // 3)
            shown = int(round(total_dots * eased))
            for i in range(shown):
                c = i % cols
                r = i // cols
                cx = pad_x + c * step_x + radius + 4
                cy = content_top + 20 + r * step_y + radius
                fill = accent if i < highlight_dots else accent2
                draw.ellipse([(cx - radius, cy - radius), (cx + radius, cy + radius)], fill=fill)
            caption = str(spec.get("legend") or f"{total_dots} units")
            draw.text((pad_x, content_bottom - 34), caption, fill=muted, font=body_font)
        else:
            # Animated stat counter + kinetic headline
            target_num = float(spec.get("target_number", 435))
            suffix = str(spec.get("suffix", ""))
            prefix = str(spec.get("prefix", ""))
            cur_num = int(round(target_num * eased))
            big_text = f"{prefix}{cur_num:,}{suffix}"
            draw.rounded_rectangle(
                [(pad_x, content_top + 12), (width - pad_x, content_bottom - 20)],
                radius=16,
                fill=panel,
                outline=accent,
                width=3,
            )
            draw.text((pad_x + 40, content_top + 48), big_text, fill=accent, font=big_font)
            subtitle = str(spec.get("subtitle") or scene.narration_text[:96])
            for idx, line in enumerate(_wrap_text(subtitle, 46 if width >= height else 26)[:3]):
                draw.text((pad_x + 40, content_top + 180 + idx * 36), line, fill=ink, font=body_font)

    # Fable (c, g): High-contrast dark pill AI-GENERATED badge on AI assets (readable on bright art).
    if scene.ai_generated:
        badge_text = scene.ai_badge_text or "ILLUSTRATION · AI-GENERATED"
        bbox = draw.textbbox((0, 0), badge_text, font=small_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        bx2 = width - pad_x
        bx1 = bx2 - tw - 28
        by1 = pad_y
        by2 = by1 + th + 16
        draw.rounded_rectangle([(bx1, by1), (bx2, by2)], radius=10, fill=(11, 14, 20, 232), outline=accent, width=2)
        draw.text((bx1 + 14, by1 + 7), badge_text, fill="#F8FAFC", font=small_font)

    # Fable learning (b) & (c): On-screen source line on every data scene (and archived/real-person scenes).
    source_text = scene.source_line or scene.licensed_media_source
    if source_text:
        src_label = f"Source: {source_text}"
        bbox = draw.textbbox((0, 0), src_label, font=small_font)
        tw = min(width - 2 * pad_x, bbox[2] - bbox[0] + 24)
        th = bbox[3] - bbox[1] + 14
        sy2 = height - max(18, int(height * 0.025))
        sy1 = sy2 - th
        draw.rounded_rectangle([(pad_x, sy1), (pad_x + tw, sy2)], radius=8, fill=(11, 14, 20, 225))
        draw.text((pad_x + 12, sy1 + 6), src_label[:110], fill="#E2E8F0", font=small_font)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return out_path


def render_motion_scene(
    scene: StoryboardScene,
    style_frame: StyleFrame,
    *,
    output_dir: Path,
    width: int,
    height: int,
    fps: int = 30,
    local_tmp_dir: Path | None = None,
    timeout_s: float = 120.0,
) -> MotionRenderArtifact:
    """Validate and render a scene to a bounded MP4 clip + half-res review frames.

    Always stages temp files on local SSD when `output_dir` is on an external USB volume (Fable ops lesson j),
    uses `proc.run_bounded` with timeout & CPU limits for ffmpeg, and never invokes Remotion.
    """
    html_bundle_path: Path | None = None
    if scene.motion_code:
        validate_motion_code(scene.motion_code)

    staging_dir, used_local_ssd = resolve_local_staging_dir(output_dir, local_tmp_dir)
    scene_stage = staging_dir / scene.scene_id
    scene_stage.mkdir(parents=True, exist_ok=True)
    final_scene_dir = output_dir / "scenes" / scene.scene_id
    final_scene_dir.mkdir(parents=True, exist_ok=True)

    try:
        if scene.motion_code:
            html_doc = build_sandboxed_html(
                scene.motion_code,
                params={"scene_id": scene.scene_id, "title": scene.title, "data": scene.data_spec},
                width=width,
                height=height,
                fps=fps,
            )
            html_bundle_path = final_scene_dir / f"{scene.scene_id}_v{scene.revision}.html"
            html_bundle_path.write_text(html_doc, encoding="utf-8")

        base_img = Path(scene.asset_path) if scene.asset_path and Path(scene.asset_path).is_file() else None

        # Render 3 keyframe stills (opening, mid-cue, peak) for crisp motion + half-res vision review.
        key_progress = (0.15, 0.55, 0.95)
        full_frames: list[Path] = []
        review_frames: list[Path] = []
        rev_w, rev_h = max(320, width // 2), max(180, height // 2)
        for idx, prog in enumerate(key_progress):
            f_path = scene_stage / f"key_{idx}.png"
            render_data_graphic_frame(
                scene,
                style_frame,
                width=width,
                height=height,
                progress=prog,
                out_path=f_path,
                base_image=base_img,
            )
            full_frames.append(f_path)
            # Half-res review frame (Fable g)
            rev_path = final_scene_dir / f"review_v{scene.revision}_{idx}.jpg"
            with Image.open(f_path) as im:
                im.resize((rev_w, rev_h)).save(rev_path, format="JPEG", quality=84)
            review_frames.append(rev_path)

        # Assemble scene clip via bounded ffmpeg subprocess (concat keyframe segments -> TV-range yuv420p)
        dur = max(1.0, float(scene.target_duration_s))
        seg_dur = round(dur / len(full_frames), 4)
        concat_txt = scene_stage / "frames.txt"
        lines: list[str] = []
        for f_path in full_frames:
            lines.append(f"file '{f_path.as_posix()}'")
            lines.append(f"duration {seg_dur}")
        lines.append(f"file '{full_frames[-1].as_posix()}'")
        concat_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")

        stage_mp4 = scene_stage / f"{scene.scene_id}_v{scene.revision}.mp4"
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_txt),
            "-vf",
            (
                f"fps={fps},scale={width}:{height}:in_range=pc:out_range=tv:out_color_matrix=bt709,"
                "format=yuv420p,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
            ),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-color_range",
            "tv",
            "-colorspace",
            "bt709",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-t",
            f"{dur:.3f}",
            "-an",
            str(stage_mp4),
        ]
        res = proc.run_bounded(cmd, timeout=timeout_s, cpu_limit=True, text=True)
        if res.returncode != 0 or not stage_mp4.is_file():
            raise MotionSandboxError(f"ffmpeg scene render failed ({res.returncode}): {res.stderr[-400:]}")

        final_mp4 = final_scene_dir / f"{scene.scene_id}_v{scene.revision}.mp4"
        shutil.copy2(stage_mp4, final_mp4)
        return MotionRenderArtifact(
            scene_id=scene.scene_id,
            clip_path=final_mp4,
            review_frames=review_frames,
            staging_dir=staging_dir,
            used_local_ssd_staging=used_local_ssd,
            renderer_kind="canvas_code_cpu",
            html_bundle_path=html_bundle_path,
        )
    finally:
        if used_local_ssd and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
