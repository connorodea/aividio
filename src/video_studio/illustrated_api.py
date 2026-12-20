"""Authenticated, tenant-isolated HTTP API for the illustrated-explainer 16:9 template (VS-15-002).

Routes (all require API key auth via ``TenantId``):
  GET  /v1/illustrated/styles                list style profiles, shot kinds, cue kinds, camera moves
  GET  /v1/illustrated/styles/{style_id}     get one built-in style profile
  POST /v1/illustrated/plan                  plan beats from chapters + ReferenceProfile + StyleProfile
  POST /v1/illustrated/validate              validate a plan (sentence coverage, cues, shot bounds, lock)
  POST /v1/illustrated/character-check       run structural SVG lock + calibrated vision check
  POST /v1/illustrated/contact-sheet         render mid-frame contact sheet preview before full render
  POST /v1/illustrated/render                parallel cached render (offline default) + ffprobe verify
  GET  /v1/illustrated/episodes              list this tenant's illustrated episodes
  GET  /v1/illustrated/episodes/{episode_id} show one tenant episode (404 for another tenant)
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from video_studio.align import Word
from video_studio.api import TenantId
from video_studio.config import get_settings
from video_studio.illustrate.character import CharacterSheet, default_sheet, lock_episode
from video_studio.illustrate.explainer import (
    CUE_KINDS,
    SHOT_KINDS,
    ChapterCardMode,
    ChapterInput,
    CharacterConsistencyError,
    ExplainerPlan,
    HistogramCharacterScorer,
    calibrate_character_threshold,
    plan_beats,
    validate_plan,
    verify_character_consistency,
)
from video_studio.illustrate.pipeline import IllustrationProvider, render_beat_stills, render_episode
from video_studio.illustrate.scenes import build_beat_svg_fragment, render_contact_sheet
from video_studio.illustrate.style_profile import (
    StyleProfile,
    default_style_profile,
    get_style_profile,
    list_style_profiles,
)
from video_studio.intel.profile import ReferenceProfile
from video_studio.render import RenderError

router = APIRouter(prefix="/v1/illustrated", tags=["illustrated"])

_EPISODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_MAX_WAV_BYTES = 50 * 1024 * 1024


class _StrictIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WordTimingIn(_StrictIn):
    text: str = Field(min_length=1, max_length=100)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)


class IllustratedPlanIn(_StrictIn):
    title: str = Field(default="Illustrated Explainer", min_length=1, max_length=160)
    chapters: list[ChapterInput] = Field(min_length=1, max_length=40)
    reference_profile: dict[str, Any]
    style_id: str | None = Field(default=None, max_length=64)
    style_profile: StyleProfile | None = None
    character_sheet: CharacterSheet | None = None
    fps: int | None = Field(default=None, ge=1, le=60)
    chapter_card_mode: ChapterCardMode = "overlay"
    chapter_card_s: float = Field(default=1.5, ge=0.0, le=6.0)
    total_narration_ms: int | None = Field(default=None, gt=0)
    episode_id: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")


class IllustratedValidateIn(_StrictIn):
    plan: ExplainerPlan
    reference_profile: dict[str, Any] | None = None
    measured_words: list[WordTimingIn] | None = None
    max_shot_s: float | None = Field(default=None, gt=0)
    min_shot_s: float | None = Field(default=None, gt=0)


class IllustratedCharacterCheckIn(_StrictIn):
    plan: ExplainerPlan
    fragments: dict[str, str] | None = None
    threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    provider: IllustrationProvider = "procedural"


class IllustratedContactSheetIn(_StrictIn):
    plan: ExplainerPlan
    episode_id: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")
    provider: IllustrationProvider = "procedural"
    columns: int = Field(default=4, ge=1, le=8)
    include_png_b64: bool = False


class IllustratedRenderIn(_StrictIn):
    plan: ExplainerPlan
    episode_id: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")
    provider: IllustrationProvider = "procedural"
    narration_wav_b64: str | None = None
    measured_words: list[WordTimingIn] | None = None
    threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    concurrency: int = Field(default=4, ge=1, le=8)
    skip_contact_sheet: bool = False
    deterministic: bool = True


def _tenant_illustrated_root(tenant_id: uuid.UUID) -> Path:
    root = (Path(get_settings().data_dir) / "tenants" / str(tenant_id) / "illustrated").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _episode_dir(tenant_id: uuid.UUID, episode_id: str) -> Path:
    if not _EPISODE_ID_RE.fullmatch(episode_id):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid episode_id")
    root = _tenant_illustrated_root(tenant_id)
    target = (root / episode_id).resolve()
    if not target.is_relative_to(root) or target == root:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid episode_id")
    return target


def _new_episode_id() -> str:
    return f"ep_{uuid.uuid4().hex[:12]}"


def _parse_profile(raw: dict[str, Any]) -> ReferenceProfile:
    try:
        return ReferenceProfile.from_dict(raw)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"invalid reference_profile: {exc}") from exc


def _resolve_style(style_id: str | None, custom: StyleProfile | None) -> StyleProfile:
    if custom is not None:
        return custom
    if style_id is not None:
        try:
            return get_style_profile(style_id)
        except KeyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return default_style_profile()


def _words_from_in(items: list[WordTimingIn] | None) -> list[Word] | None:
    if items is None:
        return None
    return [Word(text=w.text, start_ms=w.start_ms, end_ms=w.end_ms) for w in items]


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


@router.get("/styles")
def get_styles(tenant_id: TenantId) -> dict[str, Any]:
    """List available style profiles, long-form shot kinds, cue kinds, and camera moves."""
    del tenant_id
    return {
        "template_id": "illustrated-explainer",
        "canvas": [1920, 1080],
        "styles": list_style_profiles(),
        "shot_kinds": list(SHOT_KINDS),
        "cue_kinds": list(CUE_KINDS),
        "camera_moves": ["push_in", "pull_out", "parallax", "pan_left", "pan_right", "zoom_in", "zoom_out", "none"],
    }


@router.get("/styles/{style_id}")
def get_style(style_id: str, tenant_id: TenantId) -> dict[str, Any]:
    """Inspect a single built-in illustrated-explainer style profile."""
    del tenant_id
    try:
        return get_style_profile(style_id).model_dump(mode="json")
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.post("/plan", status_code=status.HTTP_201_CREATED)
def create_plan(body: IllustratedPlanIn, tenant_id: TenantId) -> dict[str, Any]:
    """Run the VS-15-002 beat planner from chapters and a VS-15-001 ReferenceProfile."""
    profile = _parse_profile(body.reference_profile)
    style = _resolve_style(body.style_id, body.style_profile)
    sheet = body.character_sheet or default_sheet()
    try:
        plan = plan_beats(
            body.chapters,
            profile,
            title=body.title,
            style_profile=style,
            character_sheet=sheet,
            fps=body.fps,
            chapter_card_mode=body.chapter_card_mode,
            chapter_card_s=body.chapter_card_s,
            total_narration_ms=body.total_narration_ms,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    report = validate_plan(plan, profile=profile)
    episode_id = body.episode_id or _new_episode_id()
    ep_dir = _episode_dir(tenant_id, episode_id)
    _write_json(ep_dir / "plan.json", plan.model_dump(mode="json"))
    _write_json(ep_dir / "plan_check.json", report.model_dump(mode="json"))
    return {
        "episode_id": episode_id,
        "plan": plan.model_dump(mode="json"),
        "plan_check": report.model_dump(mode="json"),
    }


@router.post("/validate")
def validate_episode_plan(body: IllustratedValidateIn, tenant_id: TenantId) -> dict[str, Any]:
    """Validate sentence coverage, cue word anchors, shot length bounds, and character sheet lock."""
    del tenant_id
    profile = _parse_profile(body.reference_profile) if body.reference_profile is not None else None
    words = _words_from_in(body.measured_words)
    report = validate_plan(
        body.plan,
        profile=profile,
        measured_words=words,
        max_shot_s=body.max_shot_s,
        min_shot_s=body.min_shot_s,
    )
    return report.model_dump(mode="json")


@router.post("/character-check")
async def character_check(body: IllustratedCharacterCheckIn, tenant_id: TenantId) -> dict[str, Any]:
    """Run structural SVG character-sheet lock and calibrated cross-beat vision consistency check."""
    ep_dir = _episode_dir(tenant_id, f"chk_{uuid.uuid4().hex[:10]}")

    def _run() -> dict[str, Any]:
        sheet = body.plan.character_sheet
        fragments = body.fragments or {
            beat.beat_id: build_beat_svg_fragment(beat, body.plan.style_profile, sheet) for beat in body.plan.beats
        }
        lock_report = lock_episode(fragments, sheet)
        ref_png, beat_images = render_beat_stills(body.plan, ep_dir, provider=body.provider)
        scorer = HistogramCharacterScorer()
        threshold = (
            body.threshold
            if body.threshold is not None
            else calibrate_character_threshold([ref_png], scorer, margin=0.55, floor=0.35)
        )
        vision = verify_character_consistency(ref_png, beat_images, scorer, threshold=threshold)
        return {
            "passed": lock_report.passed and vision.passed,
            "structural_lock": {
                "passed": lock_report.passed,
                "scenes": {
                    sid: {"passed": rep.passed, "violations": list(rep.violations)}
                    for sid, rep in lock_report.scenes.items()
                },
            },
            "vision_check": vision.model_dump(mode="json"),
        }

    try:
        return await run_in_threadpool(_run)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


@router.post("/contact-sheet", status_code=status.HTTP_201_CREATED)
async def create_contact_sheet(body: IllustratedContactSheetIn, tenant_id: TenantId) -> dict[str, Any]:
    """Render every shot's mid-frame into a labeled contact sheet before committing to full render."""
    episode_id = body.episode_id or _new_episode_id()
    ep_dir = _episode_dir(tenant_id, episode_id)

    def _run() -> dict[str, Any]:
        _write_json(ep_dir / "plan.json", body.plan.model_dump(mode="json"))
        ref_png, beat_images = render_beat_stills(body.plan, ep_dir, provider=body.provider)
        cs_png = ep_dir / "contact_sheet.png"
        cs_json = ep_dir / "contact_sheet.json"
        manifest = render_contact_sheet(
            body.plan.beats,
            beat_images,
            cs_png,
            columns=body.columns,
            manifest_path=cs_json,
        )
        out: dict[str, Any] = {
            "episode_id": episode_id,
            "character_reference_png": str(ref_png),
            "contact_sheet": manifest,
        }
        if body.include_png_b64:
            out["contact_sheet_png_b64"] = base64.b64encode(cs_png.read_bytes()).decode("ascii")
        return out

    try:
        return await run_in_threadpool(_run)
    except (ValueError, OSError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


@router.post("/render", status_code=status.HTTP_201_CREATED)
async def render_illustrated_episode(
    body: IllustratedRenderIn,
    tenant_id: TenantId,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    """Render a 16:9 illustrated-explainer MP4 with per-shot cache/resume, vision check, and ffprobe."""
    del idempotency_key
    episode_id = body.episode_id or _new_episode_id()
    ep_dir = _episode_dir(tenant_id, episode_id)
    words = _words_from_in(body.measured_words)

    def _run() -> dict[str, Any]:
        _write_json(ep_dir / "plan.json", body.plan.model_dump(mode="json"))
        narration_path: Path | None = None
        if body.narration_wav_b64 is not None:
            try:
                wav_bytes = base64.b64decode(body.narration_wav_b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid narration_wav_b64") from exc
            if not wav_bytes or len(wav_bytes) > _MAX_WAV_BYTES:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "narration WAV size out of bounds")
            narration_path = ep_dir / "narration_input.wav"
            narration_path.parent.mkdir(parents=True, exist_ok=True)
            narration_path.write_bytes(wav_bytes)
        receipt = render_episode(
            body.plan,
            ep_dir,
            narration_wav=narration_path,
            measured_words=words,
            provider=body.provider,
            threshold=body.threshold,
            concurrency=body.concurrency,
            skip_contact_sheet=body.skip_contact_sheet,
            deterministic=body.deterministic,
        )
        return {
            "episode_id": episode_id,
            "receipt": receipt.model_dump(mode="json"),
        }

    try:
        return await run_in_threadpool(_run)
    except HTTPException:
        raise
    except CharacterConsistencyError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except (ValueError, FileNotFoundError, RenderError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


@router.get("/episodes")
def list_episodes(tenant_id: TenantId) -> list[dict[str, Any]]:
    """List this tenant's planned or rendered illustrated-explainer episodes."""
    root = _tenant_illustrated_root(tenant_id)
    rows: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or not _EPISODE_ID_RE.fullmatch(entry.name):
            continue
        if entry.name.startswith("chk_"):
            continue
        plan_file = entry / "plan.json"
        receipt_file = entry / "render_receipt.json"
        meta_file = entry / "metadata.json"
        plan_data = json.loads(plan_file.read_text(encoding="utf-8")) if plan_file.is_file() else {}
        receipt_data = json.loads(receipt_file.read_text(encoding="utf-8")) if receipt_file.is_file() else None
        rows.append(
            {
                "episode_id": entry.name,
                "title": plan_data.get("title", entry.name),
                "style_profile_id": (plan_data.get("style_profile") or {}).get("id"),
                "beat_count": len(plan_data.get("beats", [])),
                "status": "rendered" if receipt_data is not None else "planned",
                "has_contact_sheet": (entry / "contact_sheet.png").is_file(),
                "has_metadata": meta_file.is_file(),
            }
        )
    return rows


@router.get("/episodes/{episode_id}")
def get_episode(episode_id: str, tenant_id: TenantId) -> dict[str, Any]:
    """Return one tenant-owned illustrated-explainer episode (404 if missing or another tenant's)."""
    ep_dir = _episode_dir(tenant_id, episode_id)
    if not ep_dir.is_dir():
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"illustrated episode {episode_id!r} not found")
    out: dict[str, Any] = {"episode_id": episode_id}
    for key, filename in (
        ("plan", "plan.json"),
        ("plan_check", "plan_check.json"),
        ("contact_sheet", "contact_sheet.json"),
        ("metadata", "metadata.json"),
        ("receipt", "render_receipt.json"),
    ):
        path = ep_dir / filename
        if path.is_file():
            out[key] = json.loads(path.read_text(encoding="utf-8"))
    if len(out) == 1:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"illustrated episode {episode_id!r} not found")
    return out
