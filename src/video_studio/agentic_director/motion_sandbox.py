"""Sandboxed motion-graphics scene compiler and renderer (NEVER Remotion).

Owner rule: we build our own sandboxed HTML5-Canvas / SVG / JS `frame(t, api)` motion renderer and NEVER use
Remotion (paid company license). Every director-written scene script is statically audited before execution:
  - Remotion imports or APIs are rejected immediately.
  - Network APIs (`fetch`, `XMLHttpRequest`, `WebSocket`, `http://`, `https://`, `ws://`, `wss://`),
    `eval`, `Function`, `child_process`, filesystem APIs, and `</script` escapes are rejected.
  - Headless Chromium documents are wrapped with a strict zero-network Content-Security-Policy
    (`default-src 'none'; connect-src 'none'; ...`), Chromium egress blackhole flags, and bounded via
    `proc.run_bounded(timeout=..., cpu_limit=True)`.
  - Ops lesson (j): when the work directory or Playwright browser binary lives on an external/USB volume
    (`/Volumes/...`), staging and temporary frames (and browser binaries if needed) are placed on local SSD
    (`VS_AGENTIC_DIRECTOR_LOCAL_TMP_DIR` or `tempfile.gettempdir()`) to prevent USB-drive Chromium hangs,
    then final outputs are copied back to `output_dir`.
  - `VS_AGENTIC_DIRECTOR_RENDERER=chromium|pillow|auto` selects the execution backend (default `chromium`
    whenever Playwright/Chromium is installed; `pillow` remains the offline/test fallback).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageDraw, ImageFont

from video_studio import proc
from video_studio.agentic_director.models import StoryboardScene, StyleFrame
from video_studio.agentic_director.pacing import (
    apply_ken_burns_pillow,
    can_parallax_split,
    choose_ken_burns_preset,
    inspect_scene_pacing_frames,
    max_reveal_duration_s,
    select_pacing_sample_indices,
)

RendererChoice = Literal["chromium", "pillow"]
ChromiumCaptureFn = Callable[[Path, Path, int, int, int, int, float], int]

_CAPTURE_SCRIPT = Path(__file__).resolve().parent / "_chromium_capture.py"

# Owner policy: NEVER Remotion.
_REMOTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bremotion\b", re.IGNORECASE),
    re.compile(r"@remotion/", re.IGNORECASE),
    re.compile(r"\bAbsoluteFill\b"),
    re.compile(r"\buseCurrentFrame\b"),
    re.compile(r"\buseVideoConfig\b"),
    re.compile(r"\bOffthreadVideo\b"),
    re.compile(r"\bstaticFile\s*\("),
)

# No network / no escape inside director-generated motion-graphics code.
_FORBIDDEN_CODE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("network fetch()", re.compile(r"\bfetch\s*\(")),
    ("XMLHttpRequest", re.compile(r"\bXMLHttpRequest\b")),
    ("WebSocket", re.compile(r"\bWebSocket\b")),
    ("EventSource", re.compile(r"\bEventSource\b")),
    ("sendBeacon", re.compile(r"\bsendBeacon\b")),
    ("external URL", re.compile(r"https?://", re.IGNORECASE)),
    ("WebSocket URL", re.compile(r"wss?://", re.IGNORECASE)),
    ("file URL", re.compile(r"file://", re.IGNORECASE)),
    ("dynamic import()", re.compile(r"\bimport\s*\(")),
    ("importScripts()", re.compile(r"\bimportScripts\s*\(")),
    ("eval()", re.compile(r"\beval\s*\(")),
    ("Function constructor", re.compile(r"\bnew\s+Function\b")),
    ("Node child_process", re.compile(r"\bchild_process\b")),
    ("Node fs module", re.compile(r"""require\s*\(\s*['"](?:node:)?fs['"]\s*\)""")),
    ("Node network module", re.compile(r"""require\s*\(\s*['"](?:node:)?(?:http|https|net|dns|tls)['"]\s*\)""")),
    ("window.open()", re.compile(r"\bwindow\.open\s*\(")),
    ("script tag escape", re.compile(r"</script", re.IGNORECASE)),
)

_ENTRY_POINT_RE = re.compile(
    r"(?:\bfunction\s+(?:frame|renderScene)\s*\(|\b(?:const|let|var)\s+(?:frame|renderScene)\s*=|\bwindow\.(?:frame|renderScene)\s*=)"
)

SANDBOX_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: blob: file:; connect-src 'none'; worker-src 'none'; child-src 'none'; "
    "frame-src 'none'; object-src 'none'; form-action 'none'"
)

SAFE_TOP_RATIO = 0.05
SAFE_X_RATIO = 0.05
_SOURCE_PREFIX_RE = re.compile(r"^\s*(?:sources?\s*:\s*)+", re.IGNORECASE)


def normalize_source_line(text: str | None) -> str:
    """Strip any leading 'Source:' / 'Sources:' prefix (case-insensitive, repeated) and whitespace."""
    if not text:
        return ""
    return _SOURCE_PREFIX_RE.sub("", str(text).strip()).strip()


def compute_title_safe_box(width: int, height: int) -> dict[str, int]:
    """Return canonical title-safe margins: top >= 5% height, left/right >= 5% width, bottom clear of Source bar."""
    safe_top = max(1, math.ceil(height * SAFE_TOP_RATIO))
    safe_left = max(1, math.ceil(width * SAFE_X_RATIO))
    safe_right = max(safe_left + 40, width - safe_left)
    safe_bottom = max(safe_top + 40, height - max(72, math.ceil(height * 0.07)))
    return {
        "top": safe_top,
        "left": safe_left,
        "right": safe_right,
        "bottom": safe_bottom,
        "max_width": max(40, safe_right - safe_left),
    }


def _record_missing_value(defects: list[str] | None) -> None:
    if defects is not None and "missing value" not in defects:
        defects.append("missing value")


def parse_bound_number(
    value: Any,
    *,
    field_name: str = "value",
    defects: list[str] | None = None,
) -> float | None:
    """Parse a bound numeric value strictly; missing/None/blank/bool/NaN/Inf NEVER default to 0."""
    del field_name
    if value is None or isinstance(value, bool):
        _record_missing_value(defects)
        return None
    if isinstance(value, str) and not value.strip():
        _record_missing_value(defects)
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        _record_missing_value(defects)
        return None
    if not math.isfinite(num):
        _record_missing_value(defects)
        return None
    return num


def format_bound_number(
    value: Any,
    *,
    field_name: str = "value",
    defects: list[str] | None = None,
) -> str:
    """Format a bound numeric value for display; returns empty string and records 'missing value' if invalid."""
    num = parse_bound_number(value, field_name=field_name, defects=defects)
    if num is None:
        return ""
    return f"{int(round(num)):,}"


class MotionSandboxError(ValueError):
    """Raised when director motion-graphics code violates sandbox or licensing rules."""

    def __init__(
        self,
        message: str,
        *,
        console_errors: list[str] | None = None,
        exceptions: list[str] | None = None,
        log_entries: list[str] | None = None,
        stage: str | None = None,
    ) -> None:
        super().__init__(message)
        self.console_errors: list[str] = list(console_errors or [])
        self.exceptions: list[str] = list(exceptions or [])
        self.log_entries: list[str] = list(log_entries or [])
        self.stage: str | None = stage


@dataclass(frozen=True)
class MotionRenderArtifact:
    scene_id: str
    clip_path: Path
    review_frames: list[Path]
    staging_dir: Path
    used_local_ssd_staging: bool
    renderer_kind: str  # "html_canvas_chromium" | "canvas_code_cpu"
    html_bundle_path: Path | None = None
    runtime_defects: list[str] = field(default_factory=list)
    pacing_metrics: dict[str, Any] = field(default_factory=dict)


def validate_motion_code(code: str, *, require_entry: bool = False) -> None:
    """Enforce no-Remotion and no-network/no-escape sandbox rules on director-generated motion code."""
    if not code or not code.strip():
        raise MotionSandboxError("motion-graphics scene code cannot be empty")
    if len(code) > 64_000:
        raise MotionSandboxError("motion-graphics scene code exceeds 64 KB safety limit")
    for pat in _REMOTION_PATTERNS:
        if pat.search(code):
            raise MotionSandboxError(
                "Remotion is forbidden by owner license policy; "
                "write self-contained HTML5 Canvas / SVG + JS frame(t, api) code instead."
            )
    for label, pat in _FORBIDDEN_CODE_PATTERNS:
        if pat.search(code):
            raise MotionSandboxError(f"Motion-graphics sandbox violation: {label} is forbidden (offline, no-network).")
    if require_entry and not _ENTRY_POINT_RE.search(code):
        raise MotionSandboxError(
            "Motion-graphics scene code must define `function frame(t, api)` "
            "(or `function renderScene(ctx, t, frameIdx, params)`)."
        )


def is_external_volume(path: Path) -> bool:
    """True when `path` resides on a mounted external/USB volume (e.g. macOS `/Volumes/...`)."""
    resolved = str(path.resolve()) if path.exists() else str(path)
    return resolved.startswith("/Volumes/") or resolved.startswith("/media/") or resolved.startswith("/mnt/")


def _local_scratch_root() -> Path:
    root = Path(tempfile.gettempdir())
    if is_external_volume(root):
        # TMPDIR can point at the archive disk; Chromium profiles must not inherit it.
        # Only a base directory; mkdtemp creates the private, unpredictable child.
        root = Path("/private/var/tmp" if sys.platform == "darwin" else "/tmp")  # noqa: S108
    return root


def resolve_local_staging_dir(output_dir: Path, configured_tmp: Path | None = None) -> tuple[Path, bool]:
    """Return `(staging_dir, used_local_ssd)` — ops lesson (j): stage headless Chrome & temp files on local SSD."""
    if configured_tmp is not None:
        base = configured_tmp
        base.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="vs-director-stage-", dir=base)), True
    if is_external_volume(output_dir):
        local_root = _local_scratch_root()
        return Path(tempfile.mkdtemp(prefix="vs-director-stage-", dir=local_root)), True
    stage = output_dir / ".staging"
    stage.mkdir(parents=True, exist_ok=True)
    return stage, False


def _is_executable_file(path: Path) -> bool:
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_file():
            return False
        if os.name == "posix" and not (resolved.stat().st_mode & 0o111):
            return False
        return os.access(resolved, os.X_OK)
    except OSError:
        return False


def _playwright_browser_roots() -> list[Path]:
    roots: list[Path] = []
    explicit = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if explicit:
        roots.append(Path(explicit))
    home = os.environ.get("HOME", "").strip()
    if home:
        roots.append(Path(home) / "Library" / "Caches" / "ms-playwright")
        xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
        roots.append((Path(xdg) if xdg else Path(home) / ".cache") / "ms-playwright")
    return [r for r in roots if r.is_dir()]


def _playwright_chromium_candidates() -> list[tuple[Path, bool]]:
    """Return `(executable_path, is_headless_shell)` pairs found in Playwright browser caches."""
    candidates: list[tuple[Path, bool]] = []
    for root in _playwright_browser_roots():
        # Prefer newest revision first (reverse lexicographical on directory name)
        for entry in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
            if not entry.is_dir():
                continue
            if entry.name.startswith("chromium_headless_shell-"):
                for rel in (
                    "chrome-headless-shell-mac-arm64/chrome-headless-shell",
                    "chrome-headless-shell-mac-x64/chrome-headless-shell",
                    "chrome-headless-shell-linux64/chrome-headless-shell",
                    "chrome-linux/headless_shell",
                ):
                    p = entry / rel
                    if _is_executable_file(p):
                        candidates.append((p, True))
            elif entry.name.startswith("chromium-"):
                for rel in (
                    "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
                    "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
                    "chrome-linux/chrome",
                ):
                    p = entry / rel
                    if _is_executable_file(p):
                        candidates.append((p, False))
    return candidates


def discover_chromium_executable() -> tuple[Path, bool] | None:
    """Locate an installed Chromium executable `(path, is_headless_shell)` suitable for sandboxed capture.

    Order:
    1. Explicit `VS_CHROMIUM_EXECUTABLE` env var.
    2. Playwright Chromium / `chrome-headless-shell` (local SSD first, else external volume — automatically
       staged to local SSD by `stage_chromium_to_local_ssd` per Fable ops lesson j).
    3. System Chromium / Chrome fallback when Playwright browsers are not installed.
    """
    override = os.environ.get("VS_CHROMIUM_EXECUTABLE", "").strip()
    if override:
        p = Path(override)
        if _is_executable_file(p):
            is_shell = "headless-shell" in p.name or "headless_shell" in p.name
            return p.resolve(), is_shell
        return None

    pw_candidates = _playwright_chromium_candidates()
    # Prefer local-SSD Playwright headless shell / Chromium first, then any Playwright headless shell / Chromium
    # (which `stage_chromium_to_local_ssd` copies once to local SSD so USB launches never hang).
    pw_sorted = sorted(
        pw_candidates,
        key=lambda item: (is_external_volume(item[0]), not item[1]),
    )
    if pw_sorted:
        path, is_shell = pw_sorted[0]
        return path.resolve(), is_shell

    system_candidates = [
        Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    ]
    for bin_name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        found = shutil.which(bin_name)
        if found:
            system_candidates.append(Path(found))
    for path in system_candidates:
        if _is_executable_file(path):
            return path.resolve(), False
    return None


def stage_chromium_to_local_ssd(executable: Path, local_tmp_dir: Path | None = None) -> tuple[Path, bool]:
    """If `executable` resides on an external USB volume, copy its bundle to local SSD cache (Fable lesson j)."""
    if not is_external_volume(executable):
        return executable, False
    cache_root = (local_tmp_dir or _local_scratch_root()) / "vs-director-chromium-cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    # Copy the parent bundle dir (e.g. chrome-headless-shell-mac-arm64) so sibling .dylib/.pak files stay next to it.
    bundle_dir = executable.parent
    digest = hashlib.sha256(str(bundle_dir).encode("utf-8")).hexdigest()[:12]
    target_dir = cache_root / f"{bundle_dir.name}-{digest}"
    target_exe = target_dir / executable.name
    if not _is_executable_file(target_exe):
        tmp_dir = cache_root / f".tmp-{digest}-{os.getpid()}"
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        shutil.copytree(bundle_dir, tmp_dir, symlinks=True)
        if target_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        else:
            os.replace(tmp_dir, target_dir)
    return target_exe, True


def is_chromium_available() -> bool:
    """True when a usable Playwright or local Chromium executable is installed."""
    return discover_chromium_executable() is not None


def resolve_motion_renderer(
    configured: str | None = None,
    *,
    offline_fixture: bool = False,
) -> RendererChoice:
    """Resolve active motion renderer (`chromium` or `pillow`) honoring `VS_AGENTIC_DIRECTOR_RENDERER`."""
    raw = (configured if configured is not None else os.environ.get("VS_AGENTIC_DIRECTOR_RENDERER", "")).strip().lower()
    if raw == "pillow":
        return "pillow"
    if raw == "chromium":
        return "chromium"
    # "auto" or unset: pillow for fast offline fixtures; chromium by default whenever Playwright/Chromium is installed.
    if offline_fixture:
        return "pillow"
    return "chromium" if is_chromium_available() else "pillow"


def _html_escape_attr(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def build_sandboxed_html(
    scene_code: str,
    *,
    params: dict[str, Any],
    width: int,
    height: int,
    fps: int,
    duration_s: float = 4.0,
    word_timings: list[dict[str, Any]] | None = None,
    cue_anchors: list[dict[str, Any]] | None = None,
    style_frame: StyleFrame | None = None,
    source_line: str | None = None,
    ai_badge_text: str | None = None,
    base_image_data_uri: str | None = None,
    base_image_src: str | None = None,
    parallax_split: bool = False,
) -> str:
    """Wrap validated director Canvas/SVG JS in a deterministic, zero-network HTML5 runtime document.

    Provides our own tiny Fable 5.2-inspired `frame(t, api)` runtime (word-cue timestamps, easing helpers,
    hemicycle layout, Canvas 2D + SVG layers, Source bar, AI-GENERATED pill) with zero external dependencies
    and NEVER Remotion. Also remains backward-compatible with legacy `renderScene(ctx, t, frameIdx, params)`.
    """
    validate_motion_code(scene_code)
    palette = (
        dict(style_frame.palette)
        if style_frame is not None
        else {
            "bg": "#0B1120",
            "panel": "#1E293B",
            "accent": "#F59E0B",
            "accent2": "#38BDF8",
            "ink": "#F8FAFC",
            "muted": "#94A3B8",
        }
    )
    bg_color = palette.get("bg", "#0B1120")
    accent_color = palette.get("accent", "#F59E0B")

    def _safe_json(obj: Any) -> str:
        return json.dumps(obj, sort_keys=True, ensure_ascii=False).replace("</", "<\\/")

    clean_source = normalize_source_line(source_line)
    clean_params = dict(params)
    if "source_line" in clean_params and isinstance(clean_params["source_line"], str):
        clean_params["source_line"] = normalize_source_line(clean_params["source_line"]) or None

    params_json = _safe_json(clean_params)
    words_json = _safe_json(word_timings or [])
    cues_json = _safe_json(cue_anchors or [])
    palette_json = _safe_json(palette)

    effective_base_src = base_image_src or base_image_data_uri
    max_reveal_s = max_reveal_duration_s(duration_s)
    parallax_active = bool(parallax_split and effective_base_src)
    bg_img_html = (
        f'<img id="base-image" src="{_html_escape_attr(effective_base_src)}" alt="" '
        f'style="position:absolute;inset:0;width:{width}px;height:{height}px;'
        f'object-fit:cover;transform-origin:center center;will-change:transform;z-index:0;" />'
        if effective_base_src
        else ""
    )
    parallax_img_html = (
        f'<img id="base-image-parallax" src="{_html_escape_attr(effective_base_src)}" alt="" '
        f'style="position:absolute;inset:0;width:{width}px;height:{height}px;'
        f"object-fit:cover;transform-origin:center center;will-change:transform;z-index:1;opacity:0.72;"
        f"-webkit-mask-image:radial-gradient(ellipse 52% 52% at 50% 48%, rgba(0,0,0,0.92) 0%, "
        f"rgba(0,0,0,0.42) 55%, rgba(0,0,0,0) 100%);"
        f"mask-image:radial-gradient(ellipse 52% 52% at 50% 48%, rgba(0,0,0,0.92) 0%, "
        f'rgba(0,0,0,0.42) 55%, rgba(0,0,0,0) 100%);" />'
        if parallax_active
        else ""
    )
    ai_badge_html = (
        f'<div id="vs-ai-badge" style="position:absolute;right:{max(42, int(width * 0.04))}px;'
        f"top:{max(32, int(height * 0.04))}px;z-index:20;background:rgba(11,14,20,0.9);"
        f"border:2px solid {_html_escape_attr(accent_color)};border-radius:10px;padding:7px 16px;"
        f"font:700 {max(14, int(min(width, height) * 0.019))}px/1.2 "
        f"-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
        f'letter-spacing:2px;color:#F8FAFC;">{_html_escape_attr(ai_badge_text)}</div>'
        if ai_badge_text
        else ""
    )
    source_html = (
        f'<div id="vs-source-line" style="position:absolute;left:{max(48, int(width * 0.05))}px;'
        f"bottom:{max(20, int(height * 0.025))}px;z-index:20;background:rgba(11,14,20,0.88);"
        f"border-radius:8px;padding:6px 14px;max-width:{width - 2 * max(48, int(width * 0.05))}px;"
        f"white-space:nowrap;overflow:hidden;text-overflow:ellipsis;"
        f"font:600 {max(14, int(min(width, height) * 0.018))}px/1.3 "
        f"-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
        f'color:#E2E8F0;">Source: {_html_escape_attr(clean_source[:140])}</div>'
        if clean_source
        else ""
    )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta http-equiv="Content-Security-Policy" content="{SANDBOX_CSP}" />
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0; padding: 0; width: {width}px; height: {height}px;
      overflow: hidden; background: {bg_color};
    }}
    #stage-wrap {{ position: relative; width: {width}px; height: {height}px; overflow: hidden; }}
    #stage {{ position: absolute; inset: 0; display: block; width: {width}px; height: {height}px; z-index: 5; }}
    #svg-stage {{
      position: absolute; inset: 0; width: {width}px; height: {height}px;
      z-index: 10; pointer-events: none;
    }}
  </style>
</head>
<body>
  <div id="stage-wrap">
    {bg_img_html}
    {parallax_img_html}
    <canvas id="stage" width="{width}" height="{height}"></canvas>
    <svg id="svg-stage" viewBox="0 0 {width} {height}" width="{width}" height="{height}"></svg>
    {ai_badge_html}
    {source_html}
  </div>
  <script>
    "use strict";
    // Defense-in-depth runtime lockdown behind CSP + Chromium network blackhole.
    (function() {{
      const lock = (obj, k, v) => {{
        try {{ Object.defineProperty(obj, k, {{ value: v, writable: false, configurable: false }}); }} catch (_) {{}}
      }};
      lock(window, "fetch", () => Promise.reject(new Error("fetch blocked by motion sandbox")));
      lock(window, "XMLHttpRequest", function() {{ throw new Error("XHR blocked by motion sandbox"); }});
      lock(window, "WebSocket", function() {{ throw new Error("WebSocket blocked by motion sandbox"); }});
      lock(window, "EventSource", function() {{ throw new Error("EventSource blocked by motion sandbox"); }});
      lock(window, "Worker", function() {{ throw new Error("Worker blocked by motion sandbox"); }});
      lock(window, "open", () => null);
      if (window.navigator) {{ lock(window.navigator, "sendBeacon", () => false); }}
    }})();

    window.__VS_PARAMS__ = {params_json};
    window.__VS_WORDS__ = {words_json};
    window.__VS_CUES__ = {cues_json};
    window.__VS_PALETTE__ = {palette_json};
    window.__VS_FPS__ = {int(fps)};
    window.__VS_WIDTH__ = {int(width)};
    window.__VS_HEIGHT__ = {int(height)};
    window.__VS_DURATION__ = {float(duration_s):.4f};
    window.__VS_MAX_REVEAL__ = {float(max_reveal_s):.4f};
    window.__VS_PARALLAX__ = {"true" if parallax_active else "false"};

    const canvas = document.getElementById("stage");
    const ctx = canvas.getContext("2d");
    const svg = document.getElementById("svg-stage");

    const __vsDefectSet = new Set();
    window.__VS_DEFECTS__ = [];
    window.__VS_DEFECT_DETAILS__ = [];
    const __vsRecordDefect = (code, detail) => {{
      const key = String(code || "runtime_defect");
      if (!__vsDefectSet.has(key)) {{
        __vsDefectSet.add(key);
        window.__VS_DEFECTS__.push(key);
      }}
      if (detail && window.__VS_DEFECT_DETAILS__.length < 32) {{
        window.__VS_DEFECT_DETAILS__.push(`${{key}}: ${{String(detail).slice(0, 160)}}`);
      }}
    }};

    const SAFE_TOP = Math.ceil(window.__VS_HEIGHT__ * 0.05);
    const SAFE_LEFT = Math.ceil(window.__VS_WIDTH__ * 0.05);
    const SAFE_RIGHT = Math.max(SAFE_LEFT + 40, window.__VS_WIDTH__ - SAFE_LEFT);
    const SAFE_BOTTOM_PAD = Math.max(72, Math.ceil(window.__VS_HEIGHT__ * 0.07));
    const SAFE_BOTTOM = Math.max(SAFE_TOP + 40, window.__VS_HEIGHT__ - SAFE_BOTTOM_PAD);
    const safeArea = Object.freeze({{
      top: SAFE_TOP,
      left: SAFE_LEFT,
      right: SAFE_RIGHT,
      bottom: SAFE_BOTTOM,
      width: SAFE_RIGHT - SAFE_LEFT,
      height: SAFE_BOTTOM - SAFE_TOP,
    }});

    const isValidNum = (v) => {{
      if (v === null || v === undefined || v === "" || typeof v === "boolean") return false;
      const n = Number(v);
      return Number.isFinite(n);
    }};

    const clamp = (v, a = 0, b = 1) => Math.max(a, Math.min(b, v));
    const lin = (t, a, b, from = 0, to = 1) => {{
      if (b === a) return t >= b ? to : from;
      const p = clamp((t - a) / (b - a), 0, 1);
      return from + (to - from) * p;
    }};
    const ramp = (t, a, b, from = 0, to = 1) => {{
      const p = lin(t, a, b, 0, 1);
      const e = 1 - Math.pow(1 - p, 3);
      return from + (to - from) * e;
    }};
    const io = (t, a, b, from = 0, to = 1) => {{
      const p = lin(t, a, b, 0, 1);
      const e = p < 0.5 ? 4 * p * p * p : 1 - Math.pow(-2 * p + 2, 3) / 2;
      return from + (to - from) * e;
    }};
    const pop = (t, at, d = 0.45) => {{
      const p = lin(t, at, at + d, 0, 1);
      const c1 = 1.6, c3 = c1 + 1;
      return 1 + c3 * Math.pow(p - 1, 3) + c1 * Math.pow(p - 1, 2);
    }};
    // Entrance reveal helper guaranteed to finish by min(1.2s, 25% of scene duration).
    const maxReveal = window.__VS_MAX_REVEAL__;
    const reveal = (t, delayFrac = 0, durFrac = 1) => {{
      const startS = clamp(delayFrac, 0, 0.7) * maxReveal;
      const span = clamp(durFrac, 0.15, 1) * (maxReveal - startS);
      const endS = Math.max(startS + 0.08, Math.min(maxReveal, startS + span));
      return ramp(t, startS, endS, 0, 1);
    }};
    // Smooth eased Ken Burns + optional parallax transform (bounded to never expose edges).
    const kenBurns = (t, preset = "push_right", parallax = false) => {{
      const dur = Math.max(0.5, Number(window.__VS_DURATION__) || 4);
      const p = clamp(t / dur, 0, 1);
      const sineEase = 0.5 - 0.5 * Math.cos(Math.PI * p);
      const e = 0.35 * p + 0.65 * sineEase;
      let scale = 1.07 + 0.11 * e;
      let tx = -0.024 + 0.048 * e;
      let ty = 0.010 - 0.022 * e;
      if (preset === "push_left") {{
        scale = 1.07 + 0.11 * e; tx = 0.024 - 0.048 * e; ty = -0.010 + 0.022 * e;
      }} else if (preset === "pull_up") {{
        scale = 1.18 - 0.11 * e; tx = -0.018 + 0.036 * e; ty = 0.020 - 0.040 * e;
      }} else if (preset === "pan_right") {{
        scale = 1.12 + 0.05 * e; tx = -0.034 + 0.068 * e; ty = -0.008 + 0.016 * e;
      }} else if (preset === "pan_left") {{
        scale = 1.12 + 0.05 * e; tx = 0.034 - 0.068 * e; ty = 0.008 - 0.016 * e;
      }}
      const maxShift = Math.max(0, (scale - 1) * 0.44);
      tx = clamp(tx, -maxShift, maxShift);
      ty = clamp(ty, -maxShift, maxShift);
      let pScale = scale, pTx = tx, pTy = ty;
      if (parallax) {{
        pScale = scale + 0.035 + 0.025 * e;
        const pMax = Math.max(0, (pScale - 1) * 0.44);
        pTx = clamp(tx * 1.45, -pMax, pMax);
        pTy = clamp(ty * 1.45, -pMax, pMax);
      }}
      return {{
        scale, tx, ty,
        txPx: tx * window.__VS_WIDTH__,
        tyPx: ty * window.__VS_HEIGHT__,
        parallaxScale: pScale,
        parallaxTxPx: pTx * window.__VS_WIDTH__,
        parallaxTyPx: pTy * window.__VS_HEIGHT__,
      }};
    }};
    // Never default missing/undefined/NaN numbers to 0: render nothing and log "missing value".
    const fmt = (n) => {{
      if (!isValidNum(n)) {{
        __vsRecordDefect("missing value", `fmt(${{String(n)}})`);
        return "";
      }}
      return Math.round(Number(n)).toLocaleString("en-US");
    }};
    const num = (n) => {{
      if (!isValidNum(n)) {{
        __vsRecordDefect("missing value", `num(${{String(n)}})`);
        return null;
      }}
      return Number(n);
    }};
    const bindValue = (key, sourceObj) => {{
      const root = sourceObj || (window.__VS_PARAMS__ && window.__VS_PARAMS__.data) || {{}};
      const val = root && Object.prototype.hasOwnProperty.call(root, key) ? root[key] : undefined;
      if (!isValidNum(val)) {{
        __vsRecordDefect("missing value", `bindValue(${{String(key)}})`);
        return null;
      }}
      return Number(val);
    }};

    // Runtime title-safe & missing-value guard wrapping CanvasRenderingContext2D text calls.
    (function() {{
      const origFillText = ctx.fillText.bind(ctx);
      const origStrokeText = ctx.strokeText.bind(ctx);
      const missingTokenRe = /(?:^\\s*(?:NaN|undefined|null)\\s*$|\\b(?:NaN|undefined)\\b)/i;
      const fontSizeRe = /(\\d+(?:\\.\\d+)?)px/;

      function drawGuarded(origFn, text, x, y, maxWidth) {{
        if (text === null || text === undefined || (typeof text === "number" && !Number.isFinite(text))) {{
          __vsRecordDefect("missing value", `canvas_text(${{String(text)}})`);
          return;
        }}
        const str = String(text);
        if (!str.length) return;
        if (missingTokenRe.test(str)) {{
          __vsRecordDefect("missing value", `canvas_text(${{str.slice(0, 48)}})`);
          return;
        }}

        const origFont = ctx.font;
        const m = typeof ctx.getTransform === "function"
          ? ctx.getTransform()
          : {{ a: 1, b: 0, c: 0, d: 1, e: 0, f: 0 }};
        const axisAligned = Math.abs(m.b) < 1e-6 && Math.abs(m.c) < 1e-6 && m.a > 0 && m.d > 0;
        let drawX = Number(x) || 0;
        let drawY = Number(y) || 0;
        let usedShiftTransform = false;

        try {{
          // 1. Auto-shrink font size to fit safe horizontal bounds (never clip horizontally).
          const fMatch = fontSizeRe.exec(origFont);
          let curPx = fMatch ? parseFloat(fMatch[1]) : 16;
          if (axisAligned && fMatch && curPx > 10) {{
            const canvasX = m.a * drawX + m.e;
            const align = ctx.textAlign || "start";
            let availCanvasW = safeArea.width;
            if (align === "center") {{
              const halfL = Math.max(20, canvasX - SAFE_LEFT);
              const halfR = Math.max(20, SAFE_RIGHT - canvasX);
              availCanvasW = Math.max(40, Math.min(safeArea.width, 2 * Math.min(halfL, halfR)));
            }} else if (align === "right" || align === "end") {{
              availCanvasW = Math.max(40, Math.min(canvasX, SAFE_RIGHT) - SAFE_LEFT);
            }} else {{
              availCanvasW = Math.max(40, SAFE_RIGHT - Math.max(canvasX, SAFE_LEFT));
            }}
            if (maxWidth !== undefined && Number.isFinite(Number(maxWidth)) && Number(maxWidth) > 0) {{
              availCanvasW = Math.min(availCanvasW, Number(maxWidth) * m.a);
            }}
            const measuredCanvasW = ctx.measureText(str).width * m.a;
            if (measuredCanvasW > availCanvasW) {{
              let nextPx = Math.max(10, Math.floor(curPx * (availCanvasW / measuredCanvasW) * 0.98));
              ctx.font = origFont.replace(fontSizeRe, `${{nextPx}}px`);
              while (ctx.measureText(str).width * m.a > availCanvasW && nextPx > 10) {{
                nextPx -= 1;
                ctx.font = origFont.replace(fontSizeRe, `${{nextPx}}px`);
              }}
              curPx = nextPx;
            }}
          }}

          // 2. Enforce title-safe top margin: never draw text above y = SAFE_TOP (5% height).
          const met = ctx.measureText(str);
          const tb = ctx.textBaseline || "alphabetic";
          let ascent = (typeof met.actualBoundingBoxAscent === "number" && Number.isFinite(met.actualBoundingBoxAscent))
            ? Math.max(0, met.actualBoundingBoxAscent)
            : (tb === "top" || tb === "hanging" ? 0 : (tb === "middle" ? curPx * 0.5 : curPx * 0.85));
          if (axisAligned) {{
            const canvasTop = m.d * (drawY - ascent) + m.f;
            if (canvasTop < SAFE_TOP) {{
              drawY = (SAFE_TOP - m.f) / m.d + ascent;
            }}
          }} else {{
            const wLocal = met.width || 0;
            const rawDesc = met.actualBoundingBoxDescent;
            const descent = (typeof rawDesc === "number" && Number.isFinite(rawDesc))
              ? Math.max(0, rawDesc)
              : curPx * 0.2;
            const align = ctx.textAlign || "start";
            const x0 = align === "center"
              ? drawX - wLocal / 2
              : (align === "right" || align === "end" ? drawX - wLocal : drawX);
            const x1 = x0 + wLocal;
            const y0 = drawY - ascent;
            const y1 = drawY + descent;
            const ys = [
              m.b * x0 + m.d * y0 + m.f,
              m.b * x1 + m.d * y0 + m.f,
              m.b * x0 + m.d * y1 + m.f,
              m.b * x1 + m.d * y1 + m.f,
            ];
            const minCanvasY = Math.min(...ys);
            if (minCanvasY < SAFE_TOP) {{
              ctx.save();
              ctx.setTransform(m.a, m.b, m.c, m.d, m.e, m.f + (SAFE_TOP - minCanvasY));
              usedShiftTransform = true;
            }}
          }}

          if (maxWidth !== undefined) {{
            origFn(str, drawX, drawY, maxWidth);
          }} else {{
            origFn(str, drawX, drawY);
          }}
        }} finally {{
          if (usedShiftTransform) {{
            ctx.restore();
          }}
          ctx.font = origFont;
        }}
      }}

      ctx.fillText = function(text, x, y, maxWidth) {{
        drawGuarded(origFillText, text, x, y, maxWidth);
      }};
      ctx.strokeText = function(text, x, y, maxWidth) {{
        drawGuarded(origStrokeText, text, x, y, maxWidth);
      }};
    }})();

    const drawTitle = (text, opts = {{}}) => {{
      const str = String(text || "").trim();
      if (!str) return 0;
      const x = Math.max(SAFE_LEFT, Number(opts.x !== undefined ? opts.x : SAFE_LEFT));
      const maxW = Math.max(60, Math.min(SAFE_RIGHT - x, Number(opts.maxWidth || (SAFE_RIGHT - x))));
      const defaultSz = Math.min(window.__VS_WIDTH__, window.__VS_HEIGHT__) * 0.048;
      const baseSize = Math.max(16, Math.round(Number(opts.size || defaultSz)));
      const weight = opts.weight || "700";
      const family = opts.fontFamily || 'Georgia, "Times New Roman", serif';
      const color = opts.color || (window.__VS_PALETTE__ && window.__VS_PALETTE__.ink) || "#F8FAFC";
      ctx.save();
      let sz = baseSize;
      ctx.font = `${{weight}} ${{sz}}px ${{family}}`;
      while (ctx.measureText(str).width > maxW && sz > 12) {{
        sz -= 1;
        ctx.font = `${{weight}} ${{sz}}px ${{family}}`;
      }}
      ctx.textAlign = "left";
      ctx.textBaseline = "top";
      ctx.fillStyle = color;
      const y = Math.max(SAFE_TOP, Number(opts.y !== undefined ? opts.y : SAFE_TOP));
      ctx.fillText(str, x, y, maxW);
      ctx.restore();
      return sz;
    }};
    const hemi = (n, rows = 9, r0 = 0.38, r1 = 1.0) => {{
      const total = Math.max(1, Math.round(n));
      const rc = Math.max(1, Math.round(rows));
      const radii = Array.from({{ length: rc }}, (_, i) => rc === 1 ? r1 : r0 + ((r1 - r0) * i) / (rc - 1));
      const sum = radii.reduce((a, b) => a + b, 0) || 1;
      const counts = radii.map((r) => Math.max(1, Math.round((total * r) / sum)));
      let diff = total - counts.reduce((a, b) => a + b, 0);
      for (let i = rc - 1; diff !== 0; i = (i - 1 + rc) % rc) {{
        if (counts[i] + Math.sign(diff) >= 1) {{ counts[i] += Math.sign(diff); diff -= Math.sign(diff); }}
      }}
      const pts = [];
      counts.forEach((c, i) => {{
        for (let k = 0; k < c; k++) {{
          const a = Math.PI - (Math.PI * (k + 0.5)) / c;
          pts.push({{ x: Math.cos(a) * radii[i], y: -Math.sin(a) * radii[i], a, r: radii[i] }});
        }}
      }});
      return pts.sort((p, q) => q.a - p.a || p.r - q.r);
    }};
    const cueAt = (word, fallbackS = 0.5) => {{
      if (!word) return fallbackS;
      const needle = String(word).toLowerCase();
      for (const c of window.__VS_CUES__) {{
        if (String(c.cue_word || "").toLowerCase().includes(needle)) return Number(c.start_s);
      }}
      for (const w of window.__VS_WORDS__) {{
        if (String(w.word || "").toLowerCase().includes(needle)) return Number(w.start_s);
      }}
      return fallbackS;
    }};

    const VS = {{
      ctx,
      canvas,
      svg,
      width: window.__VS_WIDTH__,
      height: window.__VS_HEIGHT__,
      fps: window.__VS_FPS__,
      duration: window.__VS_DURATION__,
      maxReveal: window.__VS_MAX_REVEAL__,
      revealEnd: window.__VS_MAX_REVEAL__,
      parallaxEnabled: window.__VS_PARALLAX__,
      frameIdx: 0,
      t: 0,
      params: window.__VS_PARAMS__,
      words: window.__VS_WORDS__,
      cues: window.__VS_CUES__,
      palette: window.__VS_PALETTE__,
      clamp,
      lin,
      ramp,
      io,
      pop,
      reveal,
      kenBurns,
      fmt,
      num,
      bindValue,
      safeArea,
      drawTitle,
      hemi,
      cueAt,
    }};
    window.VS = VS;

    {scene_code}

    window.__vsRenderFrame = function(frameIdx) {{
      const idx = Math.max(0, Math.trunc(Number(frameIdx) || 0));
      const t = idx / window.__VS_FPS__;
      VS.frameIdx = idx;
      VS.t = t;
      if (typeof frame === "function") {{
        frame(t, VS);
      }} else if (typeof window.frame === "function") {{
        window.frame(t, VS);
      }} else if (typeof renderScene === "function") {{
        renderScene(ctx, t, idx, window.__VS_PARAMS__);
      }}
    }};
    window.__vsSeek = function(tSeconds) {{
      const idx = Math.max(0, Math.round(Number(tSeconds || 0) * window.__VS_FPS__));
      window.__vsRenderFrame(idx);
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
    defects_out: list[str] | None = None,
    duration_s: float | None = None,
    parallax: bool = False,
) -> Path:
    """Offline/test Pillow fallback renderer (crisp code-drawn data graphics, Ken Burns stills + Source/AI chrome)."""
    bg = style_frame.palette.get("bg", "#0B1120")
    panel = style_frame.palette.get("panel", "#1E293B")
    accent = style_frame.palette.get("accent", "#F59E0B")
    accent2 = style_frame.palette.get("accent2", "#38BDF8")
    ink = style_frame.palette.get("ink", "#F8FAFC")
    muted = style_frame.palette.get("muted", "#94A3B8")

    spec = scene.data_spec or {}
    dur = max(1.0, float(duration_s if duration_s is not None else scene.target_duration_s))
    t_s = max(0.0, min(dur, float(progress) * dur))
    rev_end = max_reveal_duration_s(dur)
    reveal_p = max(0.0, min(1.0, t_s / max(0.12, rev_end)))
    eased = min(1.0, max(0.0, 1.0 - math.pow(1.0 - reveal_p, 3)))
    preset = choose_ken_burns_preset(scene.scene_id, spec.get("motion_preset"))
    split_strategy = str(spec.get("split_visual_strategy") or "")

    if base_image is not None and base_image.is_file():
        with Image.open(base_image) as raw_im:
            img = apply_ken_burns_pillow(
                raw_im,
                width=width,
                height=height,
                progress=progress,
                preset=preset,
                parallax=parallax,
            )
    else:
        img = Image.new("RGB", (width, height), bg)

    draw = ImageDraw.Draw(img, "RGBA")
    safe_box = compute_title_safe_box(width, height)
    pad_x = max(48, safe_box["left"])
    safe_top = safe_box["top"]
    pad_y = max(42, safe_top)

    base_title_px = max(24, int(min(width, height) * 0.044))
    big_font = _load_font(max(44, int(min(width, height) * 0.11)))
    body_font = _load_font(max(18, int(min(width, height) * 0.025)))
    small_font = _load_font(max(14, int(min(width, height) * 0.019)))

    if base_image is not None:
        if split_strategy == "still_callout_card":
            draw.rectangle([(0, 0), (width, height)], fill=(11, 14, 20, 155))
        else:
            draw.rectangle([(0, 0), (width, int(height * 0.22))], fill=(11, 14, 20, 195))
            draw.rectangle([(0, int(height * 0.84)), (width, height)], fill=(11, 14, 20, 210))

    max_title_w = max(80, width - 2 * pad_x)
    max_title_chars = 38 if width >= height else 22
    title_lines = _wrap_text(scene.title, max_title_chars)[:2]
    # Auto-shrink title font to fit within safe horizontal width.
    title_px = base_title_px
    title_font = _load_font(title_px)
    while title_px > 12:
        widest = max((draw.textbbox((0, 0), ln, font=title_font)[2] for ln in title_lines), default=0)
        if widest <= max_title_w:
            break
        title_px = max(12, title_px - 2)
        title_font = _load_font(title_px)

    y_cursor = max(pad_y, safe_top)
    for line in title_lines:
        bbox = draw.textbbox((pad_x, y_cursor), line, font=title_font)
        if bbox[1] < safe_top:
            y_cursor += safe_top - bbox[1]
        draw.text((pad_x, y_cursor), line, fill=ink, font=title_font)
        y_cursor += max(title_px + 8, int(min(width, height) * 0.052))

    # Accent underline finishes entrance by max_reveal_s and subtly tracks playback progress thereafter.
    bar_w = max(24, int(width * (0.18 + 0.14 * max(0.0, min(1.0, float(progress)))) * max(0.35, eased)))
    draw.rectangle([(pad_x, y_cursor + 4), (pad_x + bar_w, y_cursor + 10)], fill=accent)

    chart_type = str(spec.get("chart_type") or ("counter" if scene.kind == "code_graphics" else "card"))

    content_top = y_cursor + 36
    content_bottom = height - pad_y - 72
    content_h = max(120, content_bottom - content_top)

    if split_strategy == "still_callout_card" and scene.kind != "code_graphics":
        # Code-drawn editorial callout / data / pull-quote card layered cleanly over the moving still.
        card_top = max(content_top + 16, int(height * 0.30))
        card_bot = min(content_bottom - 12, int(height * 0.78))
        card_x1 = pad_x
        card_x2 = width - pad_x
        draw.rounded_rectangle(
            [(card_x1, card_top), (card_x2, card_bot)],
            radius=16,
            fill=(15, 23, 42, 224),
            outline=accent,
            width=3,
        )
        draw.rectangle([(card_x1 + 4, card_top + 16), (card_x1 + 14, card_bot - 16)], fill=accent)
        kicker = str(spec.get("callout_kicker") or "KEY DETAIL").upper()
        draw.text((card_x1 + 36, card_top + 24), kicker, fill=accent, font=small_font)
        inner_y = card_top + 56
        callout_stat = spec.get("callout_stat")
        if callout_stat:
            draw.text((card_x1 + 36, inner_y), str(callout_stat), fill=ink, font=big_font)
            inner_y += max(56, int(min(width, height) * 0.115))
        quote_txt = str(spec.get("callout_quote") or scene.narration_text[:160])
        quote_lines = _wrap_text(quote_txt, 46 if width >= height else 24)[:4]
        for q_idx, q_line in enumerate(quote_lines):
            draw.text((card_x1 + 36, inner_y + q_idx * 34), q_line, fill=ink, font=body_font)
        # Subtle progress accent rail inside the card so every beat stays visually alive.
        rail_w = max(24, int((card_x2 - card_x1 - 72) * max(0.08, min(1.0, float(progress)))))
        draw.rectangle([(card_x1 + 36, card_bot - 22), (card_x1 + 36 + rail_w, card_bot - 14)], fill=accent2)
    elif scene.kind == "code_graphics":
        if chart_type == "bar":
            items = spec.get("items") or [
                {"label": "1789", "value": 65},
                {"label": "1913", "value": 435},
                {"label": "2026", "value": 435},
            ]
            parsed_vals = [
                parse_bound_number(it.get("value"), field_name="items.value", defects=defects_out) for it in items
            ]
            finite_vals = [v for v in parsed_vals if v is not None]
            max_val = max(finite_vals, default=1.0) or 1.0
            row_h = max(44, int(content_h / max(1, len(items) + 1)))
            bar_left = pad_x + int(width * 0.22)
            bar_max_w = max(120, width - bar_left - pad_x - 120)
            for idx, item in enumerate(items[:6]):
                ry = content_top + idx * row_h + 12
                val = parsed_vals[idx]
                draw.text((pad_x, ry + 6), str(item.get("label", ""))[:18], fill=ink, font=body_font)
                draw.rounded_rectangle(
                    [(bar_left, ry), (bar_left + bar_max_w, ry + row_h - 16)],
                    radius=6,
                    fill=panel,
                )
                if val is None:
                    # Missing/NaN value: never render as 0; render nothing and let defect trigger refine.
                    continue
                bar_w = max(8, int(bar_max_w * (val / max_val) * eased))
                color = accent if idx == len(items) - 1 else accent2
                draw.rounded_rectangle(
                    [(bar_left, ry), (bar_left + bar_w, ry + row_h - 16)],
                    radius=6,
                    fill=color,
                )
                val_text = str(item.get("display") or format_bound_number(val * eased, defects=defects_out))
                if val_text:
                    draw.text((bar_left + bar_w + 14, ry + 6), val_text, fill=ink, font=body_font)
        elif chart_type == "map_dots":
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
            has_explicit_counter = "target_number" in spec or spec.get("chart_type") == "counter"
            raw_target = spec.get("target_number") if has_explicit_counter else 435
            target_num = parse_bound_number(raw_target, field_name="target_number", defects=defects_out)
            suffix = str(spec.get("suffix", ""))
            prefix = str(spec.get("prefix", ""))
            draw.rounded_rectangle(
                [(pad_x, content_top + 12), (width - pad_x, content_bottom - 20)],
                radius=16,
                fill=panel,
                outline=accent,
                width=3,
            )
            if target_num is not None:
                cur_text = format_bound_number(target_num * eased, defects=defects_out)
                if cur_text:
                    big_text = f"{prefix}{cur_text}{suffix}"
                    draw.text((pad_x + 40, content_top + 48), big_text, fill=accent, font=big_font)
            subtitle = str(spec.get("subtitle") or scene.narration_text[:96])
            for idx, line in enumerate(_wrap_text(subtitle, 46 if width >= height else 26)[:3]):
                draw.text((pad_x + 40, content_top + 180 + idx * 36), line, fill=ink, font=body_font)
            # Continuous subtle progress sweep inside card so long scenes maintain living motion.
            rail_x1 = pad_x + 40
            rail_x2 = width - pad_x - 40
            rail_y = content_bottom - 38
            draw.rectangle([(rail_x1, rail_y), (rail_x2, rail_y + 8)], fill=(15, 23, 42, 220))
            fill_w = max(16, int((rail_x2 - rail_x1) * max(0.08, min(1.0, float(progress)))))
            draw.rectangle([(rail_x1, rail_y), (rail_x1 + fill_w, rail_y + 8)], fill=accent2)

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

    source_text = normalize_source_line(scene.source_line or scene.licensed_media_source)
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


_STILL_SCENE_CODE = """
function frame(t, api) {
  const { ctx, width, height, duration, palette, params, clamp, reveal, kenBurns } = api;
  const baseImg = document.getElementById("base-image");
  const parallaxImg = document.getElementById("base-image-parallax");
  const dur = Math.max(1, Number(duration) || 4);
  const prog = clamp(t / dur, 0, 1);
  const data = (params && params.data) || {};
  const preset = String(data.motion_preset || "push_right");
  const hasParallax = Boolean(parallaxImg);

  if (baseImg) {
    const kb = typeof kenBurns === "function"
      ? kenBurns(t, preset, hasParallax)
      : {
          scale: 1.07 + 0.11 * prog,
          txPx: (-0.024 + 0.048 * prog) * width,
          tyPx: (0.010 - 0.022 * prog) * height,
          parallaxScale: 1.12 + 0.12 * prog,
          parallaxTxPx: (-0.032 + 0.064 * prog) * width,
          parallaxTyPx: (0.014 - 0.028 * prog) * height,
        };
    const bx = kb.txPx.toFixed(2);
    const by = kb.tyPx.toFixed(2);
    baseImg.style.transform = `translate3d(${bx}px, ${by}px, 0) scale(${kb.scale.toFixed(5)})`;
    if (parallaxImg) {
      const px = kb.parallaxTxPx.toFixed(2);
      const py = kb.parallaxTyPx.toFixed(2);
      const ps = kb.parallaxScale.toFixed(5);
      parallaxImg.style.transform = `translate3d(${px}px, ${py}px, 0) scale(${ps})`;
    }
    ctx.clearRect(0, 0, width, height);
  } else {
    ctx.fillStyle = palette.bg || "#0B1120";
    ctx.fillRect(0, 0, width, height);
    ctx.save();
    ctx.strokeStyle = "rgba(248,250,252,0.06)";
    ctx.lineWidth = 1;
    const step = 96;
    const offsetY = (t * 14) % step;
    for (let x = 0; x < width; x += step) {
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, height); ctx.stroke();
    }
    for (let y = offsetY; y < height; y += step) {
      ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(width, y); ctx.stroke();
    }
    ctx.restore();
  }

  const topH = Math.round(height * 0.22);
  const botY = Math.round(height * 0.84);
  const gTop = ctx.createLinearGradient(0, 0, 0, topH);
  gTop.addColorStop(0, "rgba(11,14,20,0.88)");
  gTop.addColorStop(1, "rgba(11,14,20,0)");
  ctx.fillStyle = gTop;
  ctx.fillRect(0, 0, width, topH);
  const gBot = ctx.createLinearGradient(0, botY, 0, height);
  gBot.addColorStop(0, "rgba(11,14,20,0)");
  gBot.addColorStop(1, "rgba(11,14,20,0.92)");
  ctx.fillStyle = gBot;
  ctx.fillRect(0, botY, width, height - botY);

  const safe = api.safeArea || {
    top: Math.ceil(height * 0.05),
    left: Math.ceil(width * 0.05),
    right: width - Math.ceil(width * 0.05),
  };
  const padX = Math.max(48, safe.left);
  const padY = Math.max(42, safe.top);
  const titleSize = Math.max(26, Math.round(Math.min(width, height) * 0.045));
  const rev = typeof reveal === "function" ? reveal(t, 0, 0.75) : clamp(t / Math.min(0.75, dur * 0.25), 0, 1);
  const alpha = 0.35 + 0.65 * rev;
  ctx.save();
  ctx.globalAlpha = alpha;
  const usedTitleSize = typeof api.drawTitle === "function"
    ? api.drawTitle(String(params.title || "").slice(0, 72), {
        x: padX,
        y: padY,
        size: titleSize,
        weight: "800",
        fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
        color: palette.ink || "#F8FAFC",
      })
    : (() => {
        ctx.fillStyle = palette.ink || "#F8FAFC";
        ctx.font = `800 ${titleSize}px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`;
        ctx.fillText(String(params.title || "").slice(0, 56), padX, padY + titleSize);
        return titleSize;
      })();
  ctx.fillStyle = palette.accent || "#F59E0B";
  const ruleW = Math.round(width * (0.16 + 0.14 * prog) * Math.max(0.35, rev));
  ctx.fillRect(padX, padY + usedTitleSize + 14, ruleW, 6);

  if (!baseImg) {
    const bodyText = String(params.narration || "").trim();
    if (bodyText) {
      const bodySize = Math.max(22, Math.round(Math.min(width, height) * 0.032));
      ctx.font = `600 ${bodySize}px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`;
      ctx.fillStyle = palette.ink || "#F8FAFC";
      const maxW = width - padX * 2;
      const words = bodyText.split(/\\s+/);
      const lines = [];
      let cur = "";
      for (const w of words) {
        const trial = cur ? `${cur} ${w}` : w;
        if (cur && ctx.measureText(trial).width > maxW) {
          lines.push(cur);
          cur = w;
        } else {
          cur = trial;
        }
      }
      if (cur) lines.push(cur);
      const startY = Math.round(height * 0.42);
      lines.slice(0, 5).forEach((ln, idx) => {
        ctx.fillText(ln, padX, startY + idx * Math.round(bodySize * 1.45));
      });
    }
  }
  ctx.restore();
}
""".strip()

_CALLOUT_STILL_SCENE_CODE = """
function frame(t, api) {
  const { ctx, width, height, duration, palette, params, clamp, reveal, kenBurns } = api;
  const baseImg = document.getElementById("base-image");
  const parallaxImg = document.getElementById("base-image-parallax");
  const dur = Math.max(1, Number(duration) || 4);
  const prog = clamp(t / dur, 0, 1);
  const data = (params && params.data) || {};
  const preset = String(data.motion_preset || "push_left");
  const hasParallax = Boolean(parallaxImg);

  if (baseImg) {
    const kb = typeof kenBurns === "function"
      ? kenBurns(t, preset, hasParallax)
      : {
          scale: 1.10 + 0.08 * prog,
          txPx: (0.022 - 0.044 * prog) * width,
          tyPx: (-0.010 + 0.020 * prog) * height,
          parallaxScale: 1.15 + 0.08 * prog,
          parallaxTxPx: (0.030 - 0.060 * prog) * width,
          parallaxTyPx: (-0.014 + 0.028 * prog) * height,
        };
    const bx = kb.txPx.toFixed(2);
    const by = kb.tyPx.toFixed(2);
    baseImg.style.transform = `translate3d(${bx}px, ${by}px, 0) scale(${kb.scale.toFixed(5)})`;
    if (parallaxImg) {
      const px = kb.parallaxTxPx.toFixed(2);
      const py = kb.parallaxTyPx.toFixed(2);
      const ps = kb.parallaxScale.toFixed(5);
      parallaxImg.style.transform = `translate3d(${px}px, ${py}px, 0) scale(${ps})`;
    }
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = "rgba(11, 14, 20, 0.56)";
    ctx.fillRect(0, 0, width, height);
  } else {
    ctx.fillStyle = palette.bg || "#0B1120";
    ctx.fillRect(0, 0, width, height);
  }

  const safe = api.safeArea || {
    top: Math.ceil(height * 0.05),
    left: Math.ceil(width * 0.05),
    right: width - Math.ceil(width * 0.05),
    bottom: height - Math.max(72, Math.ceil(height * 0.07)),
  };
  const padX = Math.max(48, safe.left);
  const padY = Math.max(42, safe.top);
  const rev = typeof reveal === "function" ? reveal(t, 0, 0.85) : clamp(t / Math.min(0.85, dur * 0.25), 0, 1);
  const alpha = 0.35 + 0.65 * rev;
  const slideY = Math.round((1 - rev) * 18);

  const titleSize = Math.max(24, Math.round(Math.min(width, height) * 0.042));
  ctx.save();
  ctx.globalAlpha = alpha;
  const usedTitleSize = typeof api.drawTitle === "function"
    ? api.drawTitle(String(data.callout_headline || params.title || "").slice(0, 72), {
        x: padX,
        y: padY,
        size: titleSize,
        weight: "800",
        fontFamily: 'Georgia, "Times New Roman", serif',
        color: palette.ink || "#F8FAFC",
      })
    : titleSize;
  ctx.fillStyle = palette.accent || "#F59E0B";
  ctx.fillRect(padX, padY + usedTitleSize + 12, Math.round(width * 0.22 * Math.max(0.4, rev)), 6);

  // Code-drawn callout / data / pull-quote card layered cleanly over the still.
  const cardX = padX;
  const cardW = Math.max(240, width - padX * 2);
  const cardY = Math.max(padY + usedTitleSize + 44, Math.round(height * 0.30)) + slideY;
  const cardH = Math.max(180, Math.min(Math.round(height * 0.46), safe.bottom - cardY - 20));
  ctx.fillStyle = "rgba(15, 23, 42, 0.90)";
  ctx.fillRect(cardX, cardY, cardW, cardH);
  ctx.strokeStyle = palette.accent || "#F59E0B";
  ctx.lineWidth = 3;
  ctx.strokeRect(cardX, cardY, cardW, cardH);
  ctx.fillStyle = palette.accent || "#F59E0B";
  ctx.fillRect(cardX, cardY, 10, cardH);

  const kicker = String(data.callout_kicker || "KEY DETAIL").toUpperCase();
  const kickerSize = Math.max(16, Math.round(Math.min(width, height) * 0.022));
  ctx.fillStyle = palette.accent || "#F59E0B";
  ctx.font = `700 ${kickerSize}px -apple-system, BlinkMacSystemFont, sans-serif`;
  ctx.textBaseline = "top";
  ctx.fillText(kicker, cardX + 36, cardY + 24, cardW - 72);

  let textY = cardY + 24 + kickerSize + 18;
  const statText = data.callout_stat ? String(data.callout_stat) : "";
  if (statText) {
    const statSize = Math.max(42, Math.round(Math.min(width, height) * 0.09));
    ctx.fillStyle = palette.ink || "#F8FAFC";
    ctx.font = `900 ${statSize}px Georgia, "Times New Roman", serif`;
    ctx.fillText(statText, cardX + 36, textY, cardW - 72);
    textY += Math.round(statSize * 1.15);
  }

  const quote = String(data.callout_quote || params.narration || "").trim();
  const bodySize = Math.max(20, Math.round(Math.min(width, height) * 0.030));
  ctx.fillStyle = palette.ink || "#F8FAFC";
  ctx.font = `600 ${bodySize}px -apple-system, BlinkMacSystemFont, sans-serif`;
  const maxLineW = cardW - 76;
  const words = quote.split(/\\s+/).filter(Boolean);
  const lines = [];
  let cur = "";
  for (const w of words) {
    const trial = cur ? `${cur} ${w}` : w;
    if (cur && ctx.measureText(trial).width > maxLineW) {
      lines.push(cur);
      cur = w;
    } else {
      cur = trial;
    }
  }
  if (cur) lines.push(cur);
  lines.slice(0, 4).forEach((ln, idx) => {
    ctx.fillText(ln, cardX + 36, textY + idx * Math.round(bodySize * 1.4), maxLineW);
  });

  // Living accent progress rail inside the card so continuous motion stays visible.
  const railW = Math.max(24, Math.round((cardW - 72) * Math.max(0.08, prog)));
  ctx.fillStyle = "rgba(148, 163, 184, 0.28)";
  ctx.fillRect(cardX + 36, cardY + cardH - 24, cardW - 72, 7);
  ctx.fillStyle = palette.accent2 || "#38BDF8";
  ctx.fillRect(cardX + 36, cardY + cardH - 24, railW, 7);
  ctx.restore();
}
""".strip()

STILL_SCENE_CODE = _STILL_SCENE_CODE
CALLOUT_STILL_SCENE_CODE = _CALLOUT_STILL_SCENE_CODE


def _sanitized_chromium_env(stage_dir: Path) -> dict[str, str]:
    """Minimal environment for headless Chromium capture: never leaks API keys or secrets."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(stage_dir),
        "TMPDIR": str(stage_dir),
        "LANG": "en_US.UTF-8",
    }


def _run_chromium_capture_bounded(
    html_path: Path,
    frames_dir: Path,
    *,
    stage_dir: Path,
    width: int,
    height: int,
    fps: int,
    total_frames: int,
    timeout_s: float,
    local_tmp_dir: Path | None = None,
) -> tuple[int, list[str]]:
    discovered = discover_chromium_executable()
    if discovered is None:
        raise MotionSandboxError(
            "Headless Chromium renderer requested (VS_AGENTIC_DIRECTOR_RENDERER=chromium) "
            "but no Playwright Chromium or Chrome binary was found."
        )
    exe_path, is_headless_shell = discovered
    staged_exe, _ = stage_chromium_to_local_ssd(exe_path, local_tmp_dir=local_tmp_dir)

    user_data_dir = stage_dir / "chromium_profile"
    error_report_path = stage_dir / "capture_error.json"
    meta_report_path = stage_dir / "capture_meta.json"
    if error_report_path.exists():
        error_report_path.unlink(missing_ok=True)
    if meta_report_path.exists():
        meta_report_path.unlink(missing_ok=True)
    cfg_path = stage_dir / "capture_cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "executable": str(staged_exe),
                "is_headless_shell": is_headless_shell,
                "html_path": str(html_path),
                "frames_dir": str(frames_dir),
                "user_data_dir": str(user_data_dir),
                "error_report_path": str(error_report_path),
                "meta_report_path": str(meta_report_path),
                "width": width,
                "height": height,
                "fps": fps,
                "total_frames": total_frames,
                "timeout_s": timeout_s,
            }
        ),
        encoding="utf-8",
    )
    try:
        res = proc.run_bounded(
            [sys.executable, str(_CAPTURE_SCRIPT), str(cfg_path)],
            timeout=timeout_s + 10.0,
            cpu_limit=True,
            env=_sanitized_chromium_env(stage_dir),
            text=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise MotionSandboxError(
            f"Headless Chromium frame capture timed out after {timeout_s:.1f}s",
            stage="timeout",
        ) from exc
    if res.returncode != 0:
        report: dict[str, Any] = {}
        if error_report_path.is_file():
            try:
                parsed = json.loads(error_report_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    report = parsed
            except (OSError, ValueError):
                report = {}
        tail = (res.stderr or res.stdout)[-800:]
        raise MotionSandboxError(
            f"Headless Chromium frame capture failed (exit {res.returncode}): {tail}",
            console_errors=list(report.get("console_errors") or []),
            exceptions=list(report.get("exceptions") or []),
            log_entries=list(report.get("log_entries") or []),
            stage=str(report.get("stage") or "capture"),
        )
    captured = sorted(frames_dir.glob("frame_*.png"))
    if len(captured) < total_frames:
        raise MotionSandboxError(
            f"Headless Chromium produced {len(captured)} frames, expected {total_frames}",
            stage="capture",
        )
    runtime_defects: list[str] = []
    if meta_report_path.is_file():
        try:
            meta = json.loads(meta_report_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict) and isinstance(meta.get("runtime_defects"), list):
                runtime_defects = [str(d) for d in meta["runtime_defects"] if str(d).strip()]
        except (OSError, ValueError):
            runtime_defects = []
    return len(captured), runtime_defects


def _encode_png_sequence_to_mp4(
    frames_dir: Path,
    out_mp4: Path,
    *,
    width: int,
    height: int,
    fps: int,
    dur: float,
    timeout_s: float,
) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-framerate",
        str(fps),
        "-i",
        str(frames_dir / "frame_%06d.png"),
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
        str(out_mp4),
    ]
    res = proc.run_bounded(cmd, timeout=timeout_s, cpu_limit=True, text=True)
    if res.returncode != 0 or not out_mp4.is_file():
        raise MotionSandboxError(f"ffmpeg PNG-sequence encode failed ({res.returncode}): {res.stderr[-400:]}")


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
    renderer: str | None = None,
    offline_fixture: bool = False,
    chromium_capture_fn: ChromiumCaptureFn | None = None,
) -> MotionRenderArtifact:
    """Validate and render a scene to a bounded MP4 clip + half-res review frames.

    - In `chromium` mode (default when Playwright/Chromium is installed and not `offline_fixture`),
      executes the validated HTML5 Canvas/SVG + JS `frame(t, api)` bundle frame-by-frame in sandboxed
      headless Chromium (zero-network CSP, local-SSD staging, `proc.run_bounded` limits) to PNG frames -> ffmpeg.
    - In `pillow` mode (`VS_AGENTIC_DIRECTOR_RENDERER=pillow` or offline/test fallback), draws crisp
      keyframes with Pillow and assembles via bounded ffmpeg.
    - Never invokes Remotion.
    """
    html_bundle_path: Path | None = None
    if scene.motion_code:
        validate_motion_code(scene.motion_code)

    chosen_renderer: RendererChoice = (
        "chromium"
        if chromium_capture_fn is not None and (renderer or "").strip().lower() != "pillow"
        else resolve_motion_renderer(renderer, offline_fixture=offline_fixture)
    )

    staging_dir, used_local_ssd = resolve_local_staging_dir(output_dir, local_tmp_dir)
    scene_stage = staging_dir / scene.scene_id
    scene_stage.mkdir(parents=True, exist_ok=True)
    final_scene_dir = output_dir / "scenes" / scene.scene_id
    final_scene_dir.mkdir(parents=True, exist_ok=True)

    dur = max(1.0, float(scene.target_duration_s))
    base_img = Path(scene.asset_path) if scene.asset_path and Path(scene.asset_path).is_file() else None
    parallax_ok = can_parallax_split(base_img)
    base_image_src: str | None = None
    if base_img is not None:
        ext = base_img.suffix.lower() if base_img.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") else ".png"
        base_filename = f"{scene.scene_id}_v{scene.revision}_base{ext}"
        shutil.copy2(base_img, scene_stage / base_filename)
        shutil.copy2(base_img, final_scene_dir / base_filename)
        base_image_src = f"./{base_filename}"

    split_strategy = str((scene.data_spec or {}).get("split_visual_strategy") or "")
    default_still_code = _CALLOUT_STILL_SCENE_CODE if split_strategy == "still_callout_card" else _STILL_SCENE_CODE
    effective_code = scene.motion_code or (default_still_code if chosen_renderer == "chromium" else None)
    clean_source = normalize_source_line(scene.source_line or scene.licensed_media_source) or None

    try:
        if effective_code:
            html_doc = build_sandboxed_html(
                effective_code,
                params={
                    "scene_id": scene.scene_id,
                    "title": scene.title,
                    "narration": scene.narration_text,
                    "source_line": clean_source,
                    "data": scene.data_spec,
                },
                width=width,
                height=height,
                fps=fps,
                duration_s=dur,
                word_timings=scene.word_timings,
                cue_anchors=scene.cue_anchors,
                style_frame=style_frame,
                source_line=clean_source,
                ai_badge_text=(scene.ai_badge_text or "ILLUSTRATION · AI-GENERATED") if scene.ai_generated else None,
                base_image_src=base_image_src,
                parallax_split=parallax_ok,
            )
            html_bundle_path = final_scene_dir / f"{scene.scene_id}_v{scene.revision}.html"
            html_bundle_path.write_text(html_doc, encoding="utf-8")
            stage_html = scene_stage / f"{scene.scene_id}_v{scene.revision}.html"
            stage_html.write_text(html_doc, encoding="utf-8")
        else:
            stage_html = None

        rev_w, rev_h = max(320, width // 2), max(180, height // 2)
        review_frames: list[Path] = []
        stage_mp4 = scene_stage / f"{scene.scene_id}_v{scene.revision}.mp4"

        if chosen_renderer == "chromium" and stage_html is not None:
            frames_dir = scene_stage / "frames"
            frames_dir.mkdir(parents=True, exist_ok=True)
            total_frames = max(1, int(round(dur * fps)))
            # A fixed cap fails long scenes on a loaded machine (live run 2026-12-14: 120s at frame 308).
            per_frame_s = float(os.environ.get("VS_AGENTIC_DIRECTOR_FRAME_BUDGET_S", "0.75"))
            timeout_s = max(timeout_s, 30.0 + total_frames * per_frame_s)
            runtime_defects: list[str] = []
            if chromium_capture_fn is not None:
                captured_count = chromium_capture_fn(
                    stage_html, frames_dir, width, height, fps, total_frames, timeout_s
                )
            else:
                captured_count, runtime_defects = _run_chromium_capture_bounded(
                    stage_html,
                    frames_dir,
                    stage_dir=scene_stage,
                    width=width,
                    height=height,
                    fps=fps,
                    total_frames=total_frames,
                    timeout_s=timeout_s,
                    local_tmp_dir=local_tmp_dir,
                )
            if captured_count < 1:
                raise MotionSandboxError("Chromium capture produced 0 frames")

            # Deterministic pixel pacing check (frame-to-frame motion + ink coverage after 0.8 s).
            pacing_indices = select_pacing_sample_indices(captured_count, fps, step_s=0.5)
            pacing_samples = [
                (round(f_idx / max(1, fps), 4), frames_dir / f"frame_{f_idx:06d}.png")
                for f_idx in pacing_indices
                if (frames_dir / f"frame_{f_idx:06d}.png").is_file()
            ]
            pacing_defects, pacing_metrics = inspect_scene_pacing_frames(
                pacing_samples,
                scene_id=scene.scene_id,
                duration_s=dur,
                exclude_top_right_badge=bool(scene.ai_generated),
            )
            for pd in pacing_defects:
                if pd not in runtime_defects:
                    runtime_defects.append(pd)

            # Sample 3 half-res review frames (15%, 55%, 95%) for vision-critic contact sheets.
            sample_indices = sorted(
                {
                    min(captured_count - 1, max(0, int(round((captured_count - 1) * frac))))
                    for frac in (0.15, 0.55, 0.95)
                }
            )
            for idx, frame_idx in enumerate(sample_indices):
                src_png = frames_dir / f"frame_{frame_idx:06d}.png"
                rev_path = final_scene_dir / f"review_v{scene.revision}_{idx}.jpg"
                with Image.open(src_png) as im:
                    im.convert("RGB").resize((rev_w, rev_h)).save(rev_path, format="JPEG", quality=84)
                review_frames.append(rev_path)

            _encode_png_sequence_to_mp4(
                frames_dir,
                stage_mp4,
                width=width,
                height=height,
                fps=fps,
                dur=dur,
                timeout_s=timeout_s,
            )
            final_mp4 = final_scene_dir / f"{scene.scene_id}_v{scene.revision}.mp4"
            shutil.copy2(stage_mp4, final_mp4)
            return MotionRenderArtifact(
                scene_id=scene.scene_id,
                clip_path=final_mp4,
                review_frames=review_frames,
                staging_dir=staging_dir,
                used_local_ssd_staging=used_local_ssd,
                renderer_kind="html_canvas_chromium",
                html_bundle_path=html_bundle_path,
                runtime_defects=runtime_defects,
                pacing_metrics=pacing_metrics,
            )

        # Pillow offline/test fallback: render evenly-spaced keyframes (<= 1.5 s per step) -> bounded ffmpeg concat.
        num_keys = max(3, min(16, int(math.ceil(dur / 1.5)) + 1))
        key_times = [round(dur * i / (num_keys - 1), 4) for i in range(num_keys)]
        key_progress = [max(0.08, min(1.0, t_s / dur)) if i > 0 else 0.08 for i, t_s in enumerate(key_times)]
        full_frames: list[Path] = []
        pillow_defects: list[str] = []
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
                defects_out=pillow_defects,
                duration_s=dur,
                parallax=parallax_ok,
            )
            full_frames.append(f_path)

        pacing_samples_pillow = list(zip(key_times, full_frames, strict=True))
        pacing_defects_p, pacing_metrics_p = inspect_scene_pacing_frames(
            pacing_samples_pillow,
            scene_id=scene.scene_id,
            duration_s=dur,
            exclude_top_right_badge=bool(scene.ai_generated),
        )
        for pd in pacing_defects_p:
            if pd not in pillow_defects:
                pillow_defects.append(pd)

        # Sample 3 half-res review frames (closest to 15%, 55%, 95%) for contact sheets.
        last_idx = len(full_frames) - 1
        rev_indices = sorted({min(last_idx, max(0, int(round(last_idx * frac)))) for frac in (0.15, 0.55, 0.95)})
        for idx, k_idx in enumerate(rev_indices):
            rev_path = final_scene_dir / f"review_v{scene.revision}_{idx}.jpg"
            with Image.open(full_frames[k_idx]) as im:
                im.resize((rev_w, rev_h)).save(rev_path, format="JPEG", quality=84)
            review_frames.append(rev_path)

        seg_dur = round(dur / len(full_frames), 4)
        concat_txt = scene_stage / "frames.txt"
        lines: list[str] = []
        for f_path in full_frames:
            lines.append(f"file '{f_path.as_posix()}'")
            lines.append(f"duration {seg_dur}")
        lines.append(f"file '{full_frames[-1].as_posix()}'")
        concat_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")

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
            runtime_defects=pillow_defects,
            pacing_metrics=pacing_metrics_p,
        )
    finally:
        if used_local_ssd and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
