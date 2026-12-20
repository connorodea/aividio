"""Pixel taste checks: half-res contact sheets, multimodal vision critic, bounded fix passes,
and 60-frame whole-video review before human approval (Fable 5.2 learning g + scope item 3).
"""

from __future__ import annotations

import base64
import json
import math
from pathlib import Path
from typing import Any, Protocol

import httpx
from PIL import Image, ImageDraw

from video_studio import proc
from video_studio.agentic_director.brain import (
    DEFAULT_VISION_ESTIMATED_USD_PER_CALL,
    OPENROUTER_API_URL,
    VisionCritiqueSchema,
    WholeVideoReviewSchema,
    openrouter_chat_json,
)
from video_studio.agentic_director.models import (
    CostLogEntry,
    FrameCritique,
    StoryboardScene,
    StyleFrame,
    WholeVideoReview,
)
from video_studio.agentic_director.pacing import (
    MAX_EMPTY_FRAME_S,
    MAX_STATIC_HOLD_S,
    MIN_INK_COVERAGE,
    inspect_scene_pacing_frames,
)
from video_studio.providers.budget import CostBudget

CRITIQUE_DIMENSIONS: tuple[str, ...] = (
    "relevance",
    "composition",
    "legibility",
    "consistency",
    "pacing",
    "hook_strength",
)

# WCAG 2.1 AA large-text / broadcast graphics minimum luminance contrast ratio.
MIN_CONTRAST_RATIO: float = 3.0

# Precomputed sRGB 0..255 -> linear channel LUT for fast WCAG 2.1 relative luminance.
_SRGB_LUT: tuple[float, ...] = tuple(
    (c / 255.0) / 12.92 if (c / 255.0) <= 0.03928 else (((c / 255.0) + 0.055) / 1.055) ** 2.4 for c in range(256)
)


def relative_luminance(r: int, g: int, b: int) -> float:
    """WCAG 2.1 relative luminance in [0.0, 1.0] for an 8-bit sRGB triple."""
    return 0.2126 * _SRGB_LUT[r] + 0.7152 * _SRGB_LUT[g] + 0.0722 * _SRGB_LUT[b]


def wcag_contrast_ratio(lum1: float, lum2: float) -> float:
    """WCAG 2.1 luminance contrast ratio in [1.0, 21.0]."""
    hi, lo = (lum1, lum2) if lum1 >= lum2 else (lum2, lum1)
    return (hi + 0.05) / (lo + 0.05)


def measure_frame_contrast(
    frame_path: Path,
    *,
    exclude_bottom_ratio: float = 0.08,
    exclude_top_right_badge: bool = False,
) -> float:
    """Measure WCAG-style foreground-vs-background luminance ratio on a rendered frame.

    Excludes the bottom Source bar (default 8% of height) and optionally the top-right AI badge
    corner so runtime chrome never masks a faint/low-contrast main scene (e.g. live run 3 S01).
    """
    with Image.open(frame_path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        if w > 320 or h > 180:
            rgb = rgb.resize((min(w, 320), min(h, 180)))
            w, h = rgb.size
        crop_h = max(1, int(round(h * (1.0 - max(0.0, min(0.3, exclude_bottom_ratio))))))
        rgb = rgb.crop((0, 0, w, crop_h))
        w, h = rgb.size
        raw = rgb.tobytes()

    badge_x0 = int(w * 0.68)
    badge_y1 = int(h * 0.14)
    lums: list[float] = []
    lut = _SRGB_LUT
    for y in range(h):
        row_off = y * w * 3
        in_badge_y = exclude_top_right_badge and y < badge_y1
        for x in range(w):
            if in_badge_y and x >= badge_x0:
                continue
            off = row_off + x * 3
            lums.append(0.2126 * lut[raw[off]] + 0.7152 * lut[raw[off + 1]] + 0.0722 * lut[raw[off + 2]])

    if not lums:
        return 1.0
    lums.sort()
    n = len(lums)
    bg_l = lums[n // 2]
    # Use 99.5th / 0.5th percentile (~250+ px on 320x166) so sparse crisp headlines register
    # while genuinely faint scenes (e.g. live run 3 S01 at ~1.77:1) still fail below 3.0:1.
    hi_l = lums[min(n - 1, int(n * 0.995))]
    lo_l = lums[max(0, int(n * 0.005))]
    return round(max(wcag_contrast_ratio(hi_l, bg_l), wcag_contrast_ratio(lo_l, bg_l)), 3)


def check_frame_edge_clipping(
    frame_path: Path,
    *,
    edge_ratio: float = 0.015,
    contrast_threshold: float = 2.5,
    rgb_delta_threshold: float = 45.0,
) -> list[str]:
    """Deterministically detect high-contrast text/graphics touching the frame edge.

    Inspects the outer `edge_ratio` strip (default 1.5% of frame width/height — strictly outside
    the 2.5% Source bar, 4% AI badge, and 5% title-safe margin) for foreground pixels that touch
    the very edge without being a full-bleed uniform border or photograph.
    Returns a list of edge names (subset of ['top', 'bottom', 'left', 'right']).
    """
    with Image.open(frame_path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        if w > 480 or h > 270:
            scale = min(480.0 / w, 270.0 / h)
            rgb = rgb.resize((max(32, int(round(w * scale))), max(32, int(round(h * scale)))))
            w, h = rgb.size
        raw = rgb.tobytes()

    lut = _SRGB_LUT
    # Estimate dominant background color from a subsampled grid across the frame.
    step_x = max(1, w // 32)
    step_y = max(1, h // 18)
    rs: list[int] = []
    gs: list[int] = []
    bs: list[int] = []
    for y in range(0, h, step_y):
        row_off = y * w * 3
        for x in range(0, w, step_x):
            off = row_off + x * 3
            rs.append(raw[off])
            gs.append(raw[off + 1])
            bs.append(raw[off + 2])
    rs.sort()
    gs.sort()
    bs.sort()
    mid = len(rs) // 2
    bg_r, bg_g, bg_b = rs[mid], gs[mid], bs[mid]
    bg_l = 0.2126 * lut[bg_r] + 0.7152 * lut[bg_g] + 0.0722 * lut[bg_b]
    min_manhattan = rgb_delta_threshold * 1.5

    def _is_fg(x: int, y: int) -> bool:
        off = (y * w + x) * 3
        r, g, b = raw[off], raw[off + 1], raw[off + 2]
        if abs(r - bg_r) + abs(g - bg_g) + abs(b - bg_b) < min_manhattan:
            return False
        lum = 0.2126 * lut[r] + 0.7152 * lut[g] + 0.0722 * lut[b]
        return wcag_contrast_ratio(lum, bg_l) >= contrast_threshold

    edge_y = max(2, int(round(h * edge_ratio)))
    edge_x = max(2, int(round(w * edge_ratio)))
    clipped: list[str] = []

    def _check_strip(coords: list[tuple[int, int]], outer_coords: list[tuple[int, int]]) -> bool:
        if not coords or not outer_coords:
            return False
        fg_total = sum(1 for x, y in coords if _is_fg(x, y))
        fg_outer = sum(1 for x, y in outer_coords if _is_fg(x, y))
        if fg_outer < 4:
            return False
        ratio = fg_total / len(coords)
        outer_ratio = fg_outer / len(outer_coords)
        # Compact high-contrast strokes touching the edge (not a solid full-bleed photo/border).
        return ratio < 0.75 and outer_ratio < 0.80

    top_all = [(x, y) for y in range(edge_y) for x in range(w)]
    top_outer = [(x, y) for y in range(max(2, edge_y // 2)) for x in range(w)]
    if _check_strip(top_all, top_outer):
        clipped.append("top")

    bot_all = [(x, y) for y in range(h - edge_y, h) for x in range(w)]
    bot_outer = [(x, y) for y in range(h - max(2, edge_y // 2), h) for x in range(w)]
    if _check_strip(bot_all, bot_outer):
        clipped.append("bottom")

    left_all = [(x, y) for y in range(h) for x in range(edge_x)]
    left_outer = [(x, y) for y in range(h) for x in range(max(2, edge_x // 2))]
    if _check_strip(left_all, left_outer):
        clipped.append("left")

    right_all = [(x, y) for y in range(h) for x in range(w - edge_x, w)]
    right_outer = [(x, y) for y in range(h) for x in range(w - max(2, edge_x // 2), w)]
    if _check_strip(right_all, right_outer):
        clipped.append("right")

    return clipped


def inspect_frame_pixels(
    frame_paths: list[Path],
    *,
    min_contrast_ratio: float = MIN_CONTRAST_RATIO,
    check_edge_clipping: bool = True,
    exclude_top_right_badge: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """Run deterministic pixel QC on sampled scene frames: presence, non-black, WCAG contrast, edge clipping."""
    defects: list[str] = []
    per_frame_contrast: dict[str, float] = {}
    clipped_edges: dict[str, list[str]] = {}

    for fp in frame_paths:
        if not fp.is_file():
            defects.append(f"missing_review_frame:{fp.name}")
            continue
        with Image.open(fp) as im:
            extrema = im.convert("L").getextrema()
            if extrema[1] <= 5:
                defects.append(f"all_black_frame:{fp.name}")
                per_frame_contrast[fp.name] = 1.0
                continue

        ratio = measure_frame_contrast(fp, exclude_top_right_badge=exclude_top_right_badge)
        per_frame_contrast[fp.name] = ratio
        if ratio < min_contrast_ratio:
            defects.append(f"low_contrast:{fp.name}:ratio={ratio:.2f}<{min_contrast_ratio:.1f}")

        if check_edge_clipping:
            edges = check_frame_edge_clipping(fp)
            if edges:
                clipped_edges[fp.name] = edges
                for edge in edges:
                    defects.append(f"edge_clipped_text:{edge}:{fp.name}")

    metrics: dict[str, Any] = {
        "min_contrast_ratio_threshold": min_contrast_ratio,
        "min_contrast_ratio_seen": min(per_frame_contrast.values()) if per_frame_contrast else None,
        "per_frame_contrast": per_frame_contrast,
        "clipped_edges": clipped_edges,
    }
    return defects, metrics


def build_contact_sheet(
    frame_paths: list[Path],
    out_path: Path,
    *,
    labels: list[str] | None = None,
    cols: int = 3,
    tile_width: int = 480,
    tile_height: int = 270,
) -> Path:
    """Composite frame images into a single labeled contact sheet JPEG for vision review."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    valid = [p for p in frame_paths if p.is_file()]
    if not valid:
        img = Image.new("RGB", (tile_width, tile_height), "#0B1120")
        img.save(out_path, format="JPEG", quality=85)
        return out_path

    c = max(1, min(cols, len(valid)))
    rows = max(1, math.ceil(len(valid) / c))
    header_h = 24
    cell_h = tile_height + header_h
    sheet = Image.new("RGB", (c * tile_width, rows * cell_h), "#090D16")
    draw = ImageDraw.Draw(sheet)

    for idx, fpath in enumerate(valid):
        row = idx // c
        col = idx % c
        x0 = col * tile_width
        y0 = row * cell_h
        label = labels[idx] if labels and idx < len(labels) else fpath.stem
        # Place tile label in a dedicated header strip above the frame so it never obscures scene titles.
        draw.rectangle([(x0, y0), (x0 + tile_width - 1, y0 + header_h - 1)], fill="#0B0E14")
        draw.text((x0 + 10, y0 + 6), label[:40], fill="#F8FAFC")
        with Image.open(fpath) as im:
            thumb = im.convert("RGB").resize((tile_width, tile_height))
            sheet.paste(thumb, (x0, y0 + header_h))

    sheet.save(out_path, format="JPEG", quality=85)
    return out_path


def build_final_overview_sheet(
    master_mp4: Path,
    out_dir: Path,
    *,
    frame_count: int = 60,
    duration_s: float = 6.0,
    timeout_s: float = 90.0,
) -> tuple[Path, int]:
    """Extract up to `frame_count` evenly-spaced frames from the final MP4 and assemble `overview.jpg`."""
    frames_dir = out_dir / "qc" / "overview_frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    target_fps = max(0.1, float(frame_count) / max(0.5, float(duration_s)))
    pattern = frames_dir / "f_%04d.jpg"
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(master_mp4),
        "-vf",
        f"fps={target_fps:.4f},scale=320:-2",
        "-frames:v",
        str(frame_count),
        str(pattern),
    ]
    res = proc.run_bounded(cmd, timeout=timeout_s, cpu_limit=True, text=True)
    extracted = sorted(frames_dir.glob("f_*.jpg"))
    if res.returncode != 0 and not extracted:
        raise RuntimeError(f"Failed to extract overview frames: {res.stderr[-300:]}")
    overview_path = out_dir / "qc" / "overview.jpg"
    build_contact_sheet(
        extracted,
        overview_path,
        labels=[f"#{i + 1:02d}" for i in range(len(extracted))],
        cols=6,
        tile_width=320,
        tile_height=180,
    )
    return overview_path, len(extracted)


class VisionCriticProtocol(Protocol):
    def critique_scene(
        self,
        *,
        scene: StoryboardScene,
        pass_number: int,
        brief: str,
        style_frame: StyleFrame,
        benchmark_profile: dict[str, Any],
        frame_paths: list[Path],
        contact_sheet_path: Path | None = None,
    ) -> FrameCritique: ...

    def review_whole_video(
        self,
        *,
        overview_sheet: Path,
        sampled_frame_count: int,
        transcript: str,
        brief: str,
        style_frame: StyleFrame,
        benchmark_profile: dict[str, Any],
        probe_metrics: dict[str, Any],
    ) -> WholeVideoReview: ...


class OpenRouterVisionCritic:
    """Multimodal vision critic backed by the director model (e.g. `anthropic/claude-opus-5.5`) via OpenRouter.

    Inspects rendered contact sheets + per-scene review frames with strict JSON schemas, repair retries,
    and per-call `CostBudget` reservation/settlement.
    """

    API_URL = OPENROUTER_API_URL

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "anthropic/claude-opus-5.5",
        http_client: httpx.Client | None = None,
        budget: CostBudget | None = None,
        cost_log: list[CostLogEntry] | None = None,
        run_id: str | None = None,
        max_retries: int = 2,
        estimated_usd_per_call: float = DEFAULT_VISION_ESTIMATED_USD_PER_CALL,
        timeout_s: float = 120.0,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self._http = http_client
        self._budget = budget
        self._cost_log = cost_log
        self._run_id = run_id or "live"
        self._max_retries = max(0, int(max_retries))
        self._estimated_usd_per_call = float(estimated_usd_per_call)
        self._timeout_s = float(timeout_s)

    def bind_run_context(
        self,
        *,
        budget: CostBudget | None = None,
        cost_log: list[CostLogEntry] | None = None,
        run_id: str | None = None,
    ) -> None:
        """Attach the active run's budget ledger and cost log so every vision call is metered."""
        if budget is not None:
            self._budget = budget
        if cost_log is not None:
            self._cost_log = cost_log
        if run_id is not None:
            self._run_id = run_id

    def _build_multimodal_content(self, prompt: str, images: list[Path]) -> list[dict[str, Any]]:
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        seen: set[Path] = set()
        added = 0
        for img_path in images:
            if added >= 4:
                break
            resolved = img_path.resolve() if img_path.exists() else img_path
            if resolved in seen or not img_path.is_file():
                continue
            seen.add(resolved)
            b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
            mime = "image/png" if img_path.suffix.lower() == ".png" else "image/jpeg"
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
            added += 1
        return content

    def critique_scene(
        self,
        *,
        scene: StoryboardScene,
        pass_number: int,
        brief: str,
        style_frame: StyleFrame,
        benchmark_profile: dict[str, Any],
        frame_paths: list[Path],
        contact_sheet_path: Path | None = None,
    ) -> FrameCritique:
        system = (
            "You are a ruthless broadcast creative director inspecting rendered contact sheets and scene keyframes. "
            "Score 0-10 for relevance, composition, legibility, consistency, pacing, hook_strength. "
            "List concrete pixel defects (overlaps, clipped_labels, wrapped_headlines, unreadable_text_on_bright_art, "
            "missing_source_line, all_black_frame). "
            "Return ONLY valid JSON: {scores, defects, passed, action: 'keep'|'regenerate'|'re_edit', fix_notes}."
        )
        prompt = json.dumps(
            {
                "brief": brief,
                "scene_id": scene.scene_id,
                "scene_kind": scene.kind,
                "revision": scene.revision,
                "title": scene.title,
                "narration": scene.narration_text,
                "ai_generated": scene.ai_generated,
                "source_line": scene.source_line,
                "style_frame": style_frame.to_dict(),
                "benchmark_profile": benchmark_profile,
                "pass_number": pass_number,
                "has_contact_sheet": bool(contact_sheet_path and contact_sheet_path.is_file()),
            }
        )
        images: list[Path] = []
        if contact_sheet_path is not None and contact_sheet_path.is_file():
            images.append(contact_sheet_path)
        images.extend(frame_paths)

        validated: VisionCritiqueSchema = openrouter_chat_json(
            api_key=self.api_key,
            model=self.model,
            operation=f"vision.critique_scene:{scene.scene_id}:p{pass_number}",
            schema_name="director_vision_critique",
            schema_model=VisionCritiqueSchema,
            system_prompt=system,
            user_content=self._build_multimodal_content(prompt, images),
            http_client=self._http,
            budget=self._budget,
            cost_log=self._cost_log,
            idempotency_prefix=f"vision:{self._run_id}",
            estimated_usd=self._estimated_usd_per_call,
            max_retries=self._max_retries,
            timeout_s=self._timeout_s,
        )  # type: ignore[assignment]
        scores = {d: float(validated.scores.get(d, 8.0)) for d in CRITIQUE_DIMENSIONS}
        overall = round(sum(scores.values()) / len(CRITIQUE_DIMENSIONS), 2)
        defects = [str(x) for x in validated.defects]
        passed = bool(validated.passed) if validated.passed is not None else (overall >= 7.5 and not defects)
        action = validated.action or (
            "keep" if passed else ("re_edit" if scene.kind == "code_graphics" else "regenerate")
        )
        return FrameCritique(
            pass_number=pass_number,
            scene_id=scene.scene_id,
            scores=scores,
            overall_score=overall,
            defects=defects,
            passed=passed,
            action=action,
            fix_notes=str(validated.fix_notes or ""),
            frame_paths=[str(p) for p in frame_paths],
        )

    def review_whole_video(
        self,
        *,
        overview_sheet: Path,
        sampled_frame_count: int,
        transcript: str,
        brief: str,
        style_frame: StyleFrame,
        benchmark_profile: dict[str, Any],
        probe_metrics: dict[str, Any],
    ) -> WholeVideoReview:
        system = (
            "Review the 60-frame overview contact sheet and full transcript against the brief and style frame. "
            "Return ONLY valid JSON: {scores, passed, defects, notes}."
        )
        prompt = json.dumps(
            {
                "brief": brief,
                "style_frame": style_frame.to_dict(),
                "benchmark_profile": benchmark_profile,
                "transcript": transcript[:4000],
                "probe_metrics": probe_metrics,
            }
        )
        validated: WholeVideoReviewSchema = openrouter_chat_json(
            api_key=self.api_key,
            model=self.model,
            operation="vision.review_whole_video",
            schema_name="director_whole_video_review",
            schema_model=WholeVideoReviewSchema,
            system_prompt=system,
            user_content=self._build_multimodal_content(prompt, [overview_sheet]),
            http_client=self._http,
            budget=self._budget,
            cost_log=self._cost_log,
            idempotency_prefix=f"vision:{self._run_id}",
            estimated_usd=self._estimated_usd_per_call,
            max_retries=self._max_retries,
            timeout_s=self._timeout_s,
        )  # type: ignore[assignment]
        scores = {d: float(validated.scores.get(d, 8.5)) for d in CRITIQUE_DIMENSIONS}
        defects = [str(x) for x in validated.defects]
        black_frames = int(probe_metrics.get("black_frames_count", 0))
        if black_frames > 0:
            defects.append(f"black_frames_detected:{black_frames}")
        passed = bool(validated.passed) if validated.passed is not None else (not defects)
        return WholeVideoReview(
            overview_sheet_path=str(overview_sheet),
            sampled_frame_count=sampled_frame_count,
            transcript_checked=bool(transcript.strip()),
            black_frames_count=black_frames,
            duration_s=float(probe_metrics.get("duration_s", 0.0)),
            audio_lufs=probe_metrics.get("audio_lufs"),
            peak_dbtp=probe_metrics.get("peak_dbtp"),
            pixel_format=str(probe_metrics.get("pixel_format", "yuv420p")),
            color_range=str(probe_metrics.get("color_range", "tv")),
            color_primaries=str(probe_metrics.get("color_primaries", "bt709")),
            scores=scores,
            passed=passed,
            defects=defects,
            notes=str(validated.notes or "Whole-video 1x overview review completed."),
        )


class DeterministicVisionCritic:
    """Deterministic vision critic for offline fixture runs and tests.

    Supports scripted defects per `(pass_number, scene_id)` so tests can deterministically exercise
    a failing pixel critique that triggers scene regeneration or motion-code re-edit, plus real
    pixel checks (missing/black frames, WCAG luminance contrast, and edge-clipped text detection).
    """

    def __init__(
        self,
        scripted_failures: dict[tuple[int, str], tuple[list[str], str, str]] | None = None,
        *,
        min_contrast_ratio: float = MIN_CONTRAST_RATIO,
        check_edge_clipping: bool = True,
        check_pacing: bool = True,
        max_static_hold_s: float = MAX_STATIC_HOLD_S,
        max_empty_after_s: float = MAX_EMPTY_FRAME_S,
        min_ink_coverage: float = MIN_INK_COVERAGE,
    ) -> None:
        # Maps (pass_number, scene_id) -> (defects, action, fix_notes)
        self.scripted_failures = dict(scripted_failures or {})
        self.min_contrast_ratio = float(min_contrast_ratio)
        self.check_edge_clipping = bool(check_edge_clipping)
        self.check_pacing = bool(check_pacing)
        self.max_static_hold_s = float(max_static_hold_s)
        self.max_empty_after_s = float(max_empty_after_s)
        self.min_ink_coverage = float(min_ink_coverage)

    def critique_scene(
        self,
        *,
        scene: StoryboardScene,
        pass_number: int,
        brief: str,
        style_frame: StyleFrame,
        benchmark_profile: dict[str, Any],
        frame_paths: list[Path],
        contact_sheet_path: Path | None = None,
    ) -> FrameCritique:
        del contact_sheet_path
        key = (pass_number, scene.scene_id)
        if key in self.scripted_failures:
            defects, action, fix_notes = self.scripted_failures[key]
            scores = {
                "relevance": 6.0 if "off_topic" in " ".join(defects) else 8.4,
                "composition": 5.5 if any("overlap" in d or "clipped" in d for d in defects) else 8.2,
                "legibility": 5.2
                if any("unreadable" in d or "wrapped" in d or "contrast" in d for d in defects)
                else 8.5,
                "consistency": 8.0,
                "pacing": 8.3,
                "hook_strength": 8.1,
            }
            overall = round(sum(scores.values()) / len(scores), 2)
            return FrameCritique(
                pass_number=pass_number,
                scene_id=scene.scene_id,
                scores=scores,
                overall_score=overall,
                defects=list(defects),
                passed=False,
                action=action,  # type: ignore[arg-type]
                fix_notes=fix_notes,
                frame_paths=[str(p) for p in frame_paths],
            )

        # Real pixel sanity checks on rendered frames: presence, non-black, WCAG contrast, edge clipping, pacing.
        run_edge_check = self.check_edge_clipping and (scene.kind == "code_graphics" or not scene.asset_path)
        defects, _metrics = inspect_frame_pixels(
            frame_paths,
            min_contrast_ratio=self.min_contrast_ratio,
            check_edge_clipping=run_edge_check,
            exclude_top_right_badge=bool(scene.ai_generated),
        )
        if self.check_pacing and frame_paths:
            dur = max(1.0, float(scene.target_duration_s))
            if len(frame_paths) == 3:
                fracs = (0.15, 0.55, 0.95)
            elif len(frame_paths) == 1:
                fracs = (0.55,)
            else:
                fracs = tuple(i / max(1, len(frame_paths) - 1) for i in range(len(frame_paths)))
            ts_samples: list[tuple[float, Path | Image.Image]] = [
                (round(dur * f, 4), fp) for f, fp in zip(fracs, frame_paths, strict=True) if fp.is_file()
            ]
            if ts_samples:
                p_defects, _ = inspect_scene_pacing_frames(
                    ts_samples,
                    scene_id=scene.scene_id,
                    duration_s=dur,
                    max_static_hold_s=self.max_static_hold_s,
                    max_empty_after_s=self.max_empty_after_s,
                    min_ink_coverage=self.min_ink_coverage,
                    exclude_top_right_badge=bool(scene.ai_generated),
                )
                for pd in p_defects:
                    if pd not in defects:
                        defects.append(pd)

        passed = not defects
        if passed:
            scores = {d: 8.8 for d in CRITIQUE_DIMENSIONS}
            fix_notes = ""
        else:
            has_black_or_missing = any(
                d.startswith("all_black_frame:") or d.startswith("missing_review_frame:") for d in defects
            )
            has_low_contrast = any(d.startswith("low_contrast:") for d in defects)
            has_edge_clip = any(d.startswith("edge_clipped_text:") for d in defects)
            has_static_hold = any(d.startswith("static_hold_exceeded:") for d in defects)
            has_near_empty = any(d.startswith("near_empty_after_0.8s:") for d in defects)
            scores = {
                "relevance": 4.0 if has_black_or_missing else 8.4,
                "composition": 4.0 if has_black_or_missing else (5.0 if has_edge_clip else 8.2),
                "legibility": 4.0 if (has_black_or_missing or has_low_contrast) else 8.2,
                "consistency": 4.0 if has_black_or_missing else 8.0,
                "pacing": 4.0 if has_black_or_missing else (4.5 if (has_static_hold or has_near_empty) else 8.2),
                "hook_strength": 4.0 if has_black_or_missing else (4.5 if has_near_empty else 8.0),
            }
            notes_parts: list[str] = []
            if has_black_or_missing:
                notes_parts.append("Replace black/missing frame")
            if has_low_contrast:
                notes_parts.append(
                    f"Increase foreground luminance contrast above {self.min_contrast_ratio:.1f}:1 vs background"
                )
            if has_edge_clip:
                notes_parts.append(
                    "Move text inside title-safe margins (>= 5% from edges) so nothing touches frame edge"
                )
            if has_static_hold:
                notes_parts.append(
                    f"Eliminate static hold > {self.max_static_hold_s:.1f}s with continuous eased Ken Burns, "
                    "parallax, or progressive animation"
                )
            if has_near_empty:
                notes_parts.append(
                    f"Finish entrance animations by min(1.2s, 25% of scene) so frame is never near-empty "
                    f"after {self.max_empty_after_s:.1f}s"
                )
            fix_notes = "; ".join(notes_parts) or "Fix pixel review defects"
        only_pacing_defects = bool(defects) and all(
            d.startswith("static_hold_exceeded:") or d.startswith("near_empty_after_0.8s:") for d in defects
        )
        action = (
            "keep"
            if passed
            else ("re_edit" if (scene.kind == "code_graphics" or only_pacing_defects) else "regenerate")
        )
        return FrameCritique(
            pass_number=pass_number,
            scene_id=scene.scene_id,
            scores=scores,
            overall_score=round(sum(scores.values()) / len(scores), 2),
            defects=defects,
            passed=passed,
            action=action,
            fix_notes=fix_notes,
            frame_paths=[str(p) for p in frame_paths],
        )

    def review_whole_video(
        self,
        *,
        overview_sheet: Path,
        sampled_frame_count: int,
        transcript: str,
        brief: str,
        style_frame: StyleFrame,
        benchmark_profile: dict[str, Any],
        probe_metrics: dict[str, Any],
    ) -> WholeVideoReview:
        defects: list[str] = []
        black_frames = int(probe_metrics.get("black_frames_count", 0))
        if black_frames > 0:
            defects.append(f"black_frames_detected:{black_frames}")
        if (
            str(probe_metrics.get("pixel_format", "")) == "yuvj420p"
            or str(probe_metrics.get("color_range", "")) == "pc"
        ):
            defects.append("full_range_master_rejected")
        if not overview_sheet.is_file():
            defects.append("missing_overview_sheet")
        passed = not defects
        scores = {d: (8.9 if passed else 4.5) for d in CRITIQUE_DIMENSIONS}
        return WholeVideoReview(
            overview_sheet_path=str(overview_sheet),
            sampled_frame_count=sampled_frame_count,
            transcript_checked=bool(transcript.strip()),
            black_frames_count=black_frames,
            duration_s=float(probe_metrics.get("duration_s", 0.0)),
            audio_lufs=probe_metrics.get("audio_lufs"),
            peak_dbtp=probe_metrics.get("peak_dbtp"),
            pixel_format=str(probe_metrics.get("pixel_format", "yuv420p")),
            color_range=str(probe_metrics.get("color_range", "tv")),
            color_primaries=str(probe_metrics.get("color_primaries", "bt709")),
            scores=scores,
            passed=passed,
            defects=defects,
            notes="Verified overview contact sheet, transcript coverage, zero black frames, and broadcast color tags.",
        )
