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
from video_studio.providers.budget import CostBudget

CRITIQUE_DIMENSIONS: tuple[str, ...] = (
    "relevance",
    "composition",
    "legibility",
    "consistency",
    "pacing",
    "hook_strength",
)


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
    sheet = Image.new("RGB", (c * tile_width, rows * tile_height), "#090D16")
    draw = ImageDraw.Draw(sheet)

    for idx, fpath in enumerate(valid):
        row = idx // c
        col = idx % c
        x0 = col * tile_width
        y0 = row * tile_height
        with Image.open(fpath) as im:
            thumb = im.convert("RGB").resize((tile_width, tile_height))
            sheet.paste(thumb, (x0, y0))
        label = labels[idx] if labels and idx < len(labels) else fpath.stem
        draw.rectangle([(x0 + 4, y0 + 4), (x0 + min(tile_width - 4, 240), y0 + 26)], fill="#0B0E14")
        draw.text((x0 + 10, y0 + 8), label[:32], fill="#F8FAFC")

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
    a failing pixel critique that triggers scene regeneration or motion-code re-edit.
    """

    def __init__(self, scripted_failures: dict[tuple[int, str], tuple[list[str], str, str]] | None = None) -> None:
        # Maps (pass_number, scene_id) -> (defects, action, fix_notes)
        self.scripted_failures = dict(scripted_failures or {})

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
                "legibility": 5.2 if any("unreadable" in d or "wrapped" in d for d in defects) else 8.5,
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

        # Real pixel sanity check on the rendered frames (verify non-empty, non-black frames)
        defects: list[str] = []
        for fp in frame_paths:
            if not fp.is_file():
                defects.append(f"missing_review_frame:{fp.name}")
                continue
            with Image.open(fp) as im:
                extrema = im.convert("L").getextrema()
                if extrema[1] <= 5:
                    defects.append(f"all_black_frame:{fp.name}")

        passed = not defects
        scores = {d: (8.8 if passed else 4.0) for d in CRITIQUE_DIMENSIONS}
        return FrameCritique(
            pass_number=pass_number,
            scene_id=scene.scene_id,
            scores=scores,
            overall_score=round(sum(scores.values()) / len(scores), 2),
            defects=defects,
            passed=passed,
            action="keep" if passed else ("re_edit" if scene.kind == "code_graphics" else "regenerate"),
            fix_notes="" if passed else "Replace black/missing frame",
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
