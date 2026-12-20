"""DB-backed film manifest, canonical `timeline.Timeline` builder, and Commissioning-backed approvals.

No JSON file store and no second approval table:
- Film manifests live in Postgres (`films` table, tenant-scoped, Job-backed).
- Every scene plan compiles deterministically into a validated `video_studio.timeline.Timeline`.
- Film editorial plan approvals and shot reference-frame gates both use the existing
  `Commission` / `CommissionRevision` / `CommissionDecision` / `CommissionBrief` workflow
  via `video_studio.commissioning.service.CommissioningService`.
- Rendered media stays in its producing job directory (`storage.job_dir`), referenced by
  `(job_id, file, sha256)` in `Film.artifacts` and `CommissionRevision.payload`.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import channels, style_bible
from video_studio.commissioning.hashing import content_hash
from video_studio.commissioning.service import CommissioningService, Conflict
from video_studio.db import (
    ChannelProfile,
    Commission,
    CommissionDecision,
    CommissioningEvidenceSnapshot,
    CommissioningRun,
    CommissionRevision,
    Film,
    utcnow,
)
from video_studio.director.models import StyleBible
from video_studio.film_sfx import SFX_NAMES, normalize_sfx_name
from video_studio.film_styles import normalize_style_id
from video_studio.storage import job_dir
from video_studio.timeline import (
    Asset,
    AudioClip,
    Card,
    Motion,
    Provenance,
    Timeline,
    VisualClip,
)

FilmStatus = Literal[
    "planning",
    "awaiting_approval",
    "approved",
    "rendering",
    "rendered",
    "exported",
    "failed",
]

SceneKind = Literal["calm", "montage", "closeup", "title_card"]

_COMMISSION_TO_GATE_STATUS = {
    "ready_for_review": "awaiting_approval",
    "draft": "awaiting_approval",
    "deferred": "awaiting_approval",
    "approved": "approved",
    "dispatched": "approved",
    "rejected": "rejected",
    "superseded": "rejected",
}

_CAMERA_TO_MOTION: dict[str, Motion] = {
    "locked": "none",
    "static": "none",
    "slow_push_in": "push_in",
    "push_in": "push_in",
    "pull_out": "pull_out",
    "parallax_scroll": "parallax",
    "pan_left": "pan_left",
    "pan_right": "pan_right",
    "hard_cut_closeup": "zoom_in",
}


class FrameGateError(RuntimeError):
    """Raised when a full render is attempted before its commissioning reference-frame decision is approved."""


# ---------- Structured LLM/API scene contracts ----------


class FilmIdea(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=1, le=20)
    title: str = Field(min_length=2, max_length=160)
    summary: str = Field(min_length=10, max_length=600)
    true_story: bool = False
    fact_check_required: bool = False
    fact_check_notes: str = Field(default="", max_length=400)


class FilmIdeasPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ideas: list[FilmIdea] = Field(min_length=1, max_length=20)


class FilmScene(BaseModel):
    """One beat's editorial instructions; compiled into `timeline.VisualClip` + `timeline.Card`."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^sc\d{1,3}$")
    duration_s: float = Field(gt=0.2, le=60.0)
    kind: SceneKind = "calm"
    visual: str = Field(min_length=3, max_length=500)
    camera: str = Field(default="locked", max_length=120)
    narrator_text: str = Field(default="", max_length=240)
    dialogue_text: str = Field(default="", max_length=240)
    hud_day: int | None = Field(default=None, ge=0, le=9999)
    hud_pop: str = Field(default="", max_length=40)
    sfx: list[str] = Field(default_factory=list, max_length=8)
    impact_flash: bool = False
    has_shadow: bool = False
    prop_label: str = Field(default="", max_length=60)

    @field_validator("sfx")
    @classmethod
    def _clean_sfx(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            try:
                cue = normalize_sfx_name(item)
            except ValueError:
                continue
            if cue in SFX_NAMES and cue not in cleaned:
                cleaned.append(cue)
        return cleaned


class FilmScenePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=160)
    scenes: list[FilmScene] = Field(min_length=1, max_length=80)


class FilmThumbnailConcept(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=1, le=3)
    text: str = Field(min_length=1, max_length=60)
    visual: str = Field(min_length=3, max_length=300)
    accent: str = Field(default="", max_length=32)

    @field_validator("text")
    @classmethod
    def _max_three_words(cls, value: str) -> str:
        words = value.strip().split()
        if not words:
            raise ValueError("thumbnail text cannot be empty")
        if len(words) > 3:
            words = words[:3]
        return " ".join(words)


class FilmThumbnailsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thumbnails: list[FilmThumbnailConcept] = Field(min_length=3, max_length=3)


class FilmTitlesPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    titles: list[str] = Field(min_length=5, max_length=5)


def enforce_text_rules(scenes: list[FilmScene], bible_config: dict[str, Any] | StyleBible) -> list[FilmScene]:
    """Clamp narrator text word count to the active `StyleBible.narrator_max_words`."""
    cfg = style_bible.parse_style_bible(bible_config)
    max_words = cfg.narrator_max_words
    fixed: list[FilmScene] = []
    for idx, scene in enumerate(scenes, start=1):
        words = scene.narrator_text.strip().split()
        trimmed = " ".join(words[:max_words]) if len(words) > max_words else scene.narrator_text.strip()
        fixed.append(scene.model_copy(update={"id": f"sc{idx}", "narrator_text": trimmed}))
    return fixed


def build_film_timeline(
    scenes: list[FilmScene],
    bible: StyleBible | dict[str, Any] | None,
    *,
    video_asset_path: str = "output.mp4",
    video_sha256: str = "",
    audio_asset_path: str | None = None,
    audio_sha256: str = "",
) -> Timeline:
    """Compile a film scene list into a validated canonical `video_studio.timeline.Timeline`."""
    cfg = style_bible.parse_style_bible(bible)
    assets: list[Asset] = []
    items: list[VisualClip | AudioClip | Card] = []
    cursor_ms = 0

    placeholder_sha = "0" * 64
    for idx, sc in enumerate(scenes, start=1):
        dur_ms = max(250, int(round(sc.duration_s * 1000)))
        asset_id = f"film_scene_{idx}"
        assets.append(
            Asset(
                id=asset_id,
                kind="video",
                path=video_asset_path,
                sha256=video_sha256 or placeholder_sha,
                provenance=Provenance(source="graphics:render_scene", license="procedural-original"),
            )
        )
        motion: Motion = _CAMERA_TO_MOTION.get(sc.camera.strip().lower(), "none")
        items.append(VisualClip(asset_id=asset_id, start_ms=cursor_ms, duration_ms=dur_ms, motion=motion))
        if sc.narrator_text or sc.dialogue_text:
            lines = [t for t in (sc.dialogue_text[:120],) if t]
            items.append(
                Card(
                    role="text",
                    heading=(sc.narrator_text or sc.id)[:80],
                    lines=lines,
                    footer=(f"{cfg.hud_counter} {sc.hud_day}" if sc.hud_day is not None else "")[:120],
                    start_ms=cursor_ms,
                    duration_ms=dur_ms,
                )
            )
        cursor_ms += dur_ms

    total_ms = max(250, cursor_ms)
    if audio_asset_path:
        assets.append(
            Asset(
                id="film_sfx_bed",
                kind="audio",
                path=audio_asset_path,
                sha256=audio_sha256 or placeholder_sha,
                provenance=Provenance(source="video_studio.film_sfx", license="procedural-original"),
            )
        )
        items.append(AudioClip(asset_id="film_sfx_bed", start_ms=0, duration_ms=total_ms, gain_db=0.0))

    return Timeline(
        width=cfg.width,
        height=cfg.height,
        fps=cfg.fps,
        duration_ms=total_ms,
        assets=assets,
        items=items,
    )


def film_spec_digest(style_id: str, bible_dict: dict[str, Any], scenes: list[FilmScene]) -> str:
    """Deterministic hash of scenes + style + style bible, used to bind commissioning frame approvals."""
    payload = {
        "style_id": normalize_style_id(style_id),
        "style_bible": bible_dict,
        "scenes": [s.model_dump(mode="json") for s in scenes],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def parse_film_scenes(raw_scenes: list[dict[str, Any]]) -> list[FilmScene]:
    return [FilmScene.model_validate(s) for s in (raw_scenes or [])]


# ---------- DB Film Manifest CRUD ----------


def create_film_row(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    idea: str,
    title: str,
    style_id: str,
    style_bible_dict: dict[str, Any],
    channel_profile_id: uuid.UUID | None = None,
    profile_version: int | None = None,
) -> Film:
    row = Film(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        channel_profile_id=channel_profile_id,
        profile_version=profile_version,
        idea=idea,
        title=title[:200],
        style_id=normalize_style_id(style_id),
        style_bible=style_bible_dict,
        timeline=None,
        scene_plan=[],
        status="planning",
        revision=1,
        artifacts={},
        titles=[],
    )
    db.add(row)
    db.flush()
    return row


def get_film_row(db: Session, tenant_id: uuid.UUID, film_id: uuid.UUID, *, lock: bool = False) -> Film | None:
    q = select(Film).where(Film.id == film_id, Film.tenant_id == tenant_id)
    if lock:
        q = q.with_for_update()
    return db.execute(q).scalar_one_or_none()


def list_film_rows(db: Session, tenant_id: uuid.UUID, limit: int = 50) -> list[Film]:
    return list(
        db.execute(
            select(Film).where(Film.tenant_id == tenant_id).order_by(Film.updated_at.desc()).limit(limit)
        ).scalars()
    )


def serialize_film(db: Session, row: Film) -> dict[str, Any]:
    scenes = parse_film_scenes(row.scene_plan or [])
    total_s = round(sum(s.duration_s for s in scenes), 2)
    commission_status: str | None = None
    decisions: list[dict[str, Any]] = []
    if row.commission_id is not None:
        comm = db.execute(
            select(Commission).where(Commission.id == row.commission_id, Commission.tenant_id == row.tenant_id)
        ).scalar_one_or_none()
        if comm is not None:
            commission_status = comm.status
            dec_rows = (
                db.execute(
                    select(CommissionDecision)
                    .where(
                        CommissionDecision.commission_id == comm.id,
                        CommissionDecision.tenant_id == row.tenant_id,
                    )
                    .order_by(CommissionDecision.created_at.asc())
                )
                .scalars()
                .all()
            )
            decisions = [
                {
                    "decision_id": str(d.id),
                    "revision": d.revision,
                    "decision": d.decision,
                    "notes": d.notes,
                    "created_at": d.created_at.isoformat(),
                }
                for d in dec_rows
            ]

    artifacts = dict(row.artifacts or {})
    return {
        "id": str(row.id),
        "tenant_id": str(row.tenant_id),
        "channel_profile_id": str(row.channel_profile_id) if row.channel_profile_id else None,
        "profile_version": row.profile_version,
        "commission_id": str(row.commission_id) if row.commission_id else None,
        "commission_status": commission_status,
        "shot_commission_id": str(row.shot_commission_id) if row.shot_commission_id else None,
        "frame_gate_id": str(row.shot_commission_id) if row.shot_commission_id else None,
        "idea": row.idea,
        "title": row.title,
        "style_id": row.style_id,
        "style_bible_id": str(row.channel_profile_id) if row.channel_profile_id else None,
        "style_bible_version": row.profile_version,
        "style_bible": row.style_bible,
        "status": row.status,
        "revision": row.revision,
        "scenes": [s.model_dump(mode="json") for s in scenes],
        "timeline": row.timeline,
        "total_duration_s": total_s,
        "decisions": decisions,
        "latest_plan_job_id": str(row.latest_plan_job_id) if row.latest_plan_job_id else None,
        "latest_render_job_id": str(row.latest_render_job_id) if row.latest_render_job_id else None,
        "latest_export_job_id": str(row.latest_export_job_id) if row.latest_export_job_id else None,
        "latest_thumbnails_job_id": str(row.latest_thumbnails_job_id) if row.latest_thumbnails_job_id else None,
        "latest_titles_job_id": str(row.latest_titles_job_id) if row.latest_titles_job_id else None,
        "artifacts": artifacts,
        "thumbnails": artifacts.get("thumbnails", []),
        "titles": list(row.titles or []),
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


# ---------- Commissioning-backed Approvals (Film Plan + Shot Reference-Frame Gate) ----------


def _ensure_commission_channel(
    db: Session, tenant_id: uuid.UUID, channel_profile_id: uuid.UUID | None
) -> ChannelProfile:
    if channel_profile_id is not None:
        profile = channels.owned(db, tenant_id, channel_profile_id)
        if profile is not None:
            return profile
    return style_bible.ensure_default_channel(db, tenant_id)


def _create_commission(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    profile: ChannelProfile,
    source_kind: str,
    topic_key: str,
    payload: dict[str, Any],
) -> Commission:
    now = datetime.now(UTC)
    ver = channels.current_version(db, profile)
    snapshot = CommissioningEvidenceSnapshot(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        channel_profile_id=profile.id,
        source_kind=source_kind,
        fixture_id=None,
        freshness_status="internal",
        content_hash=content_hash(payload),
        created_at=now,
    )
    db.add(snapshot)
    db.flush()

    run = CommissioningRun(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        channel_profile_id=profile.id,
        profile_version=ver.version,
        profile_content_hash=content_hash(ver.config),
        snapshot_id=snapshot.id,
        requested_count=1,
        produced_count=1,
        shortfall=None,
        planner_mode="film_director",
        created_at=now,
    )
    db.add(run)
    db.flush()

    cid = uuid.uuid4()
    comm = Commission(
        id=cid,
        tenant_id=tenant_id,
        run_id=run.id,
        channel_profile_id=profile.id,
        profile_version=ver.version,
        topic_key=topic_key[:64],
        status="ready_for_review",
        current_revision=1,
        created_at=now,
        updated_at=now,
    )
    db.add(comm)
    db.flush()

    rev_payload = {
        **payload,
        "commission_id": str(cid),
        "revision": 1,
        "channel_profile_id": str(profile.id),
        "profile_version": ver.version,
    }
    db.add(
        CommissionRevision(
            tenant_id=tenant_id,
            commission_id=cid,
            revision=1,
            status="ready_for_review",
            payload=rev_payload,
            content_hash=content_hash(rev_payload),
            created_at=now,
        )
    )
    db.flush()
    return comm


def _film_commission_payload(row: Film, scenes: list[FilmScene], timeline_dict: dict[str, Any]) -> dict[str, Any]:
    total_s = max(1, int(round(sum(s.duration_s for s in scenes))))
    return {
        "kind": "film_plan",
        "film_id": str(row.id),
        "style_id": row.style_id,
        "title": row.title,
        "hook": scenes[0].narrator_text if scenes and scenes[0].narrator_text else row.title,
        "angle": row.idea[:600],
        "format": "film",
        "production_mode": "animation",
        "target_length_seconds": total_s,
        "outline": [f"{s.id}: {s.narrator_text or s.visual[:80]}" for s in scenes],
        "visual_plan": [s.visual for s in scenes],
        "asset_requirements": ["graphics:render_scene", "video_studio.film_sfx"],
        "cta": "",
        "estimated_cost_usd": 0.0,
        "evidence_ids": [],
        "evidence_citations": [],
        "confidence": "director_plan",
        "assumptions": ["No-voiceover code-drawn animation rendered via graphics.render.render_scene."],
        "scenes": [s.model_dump(mode="json") for s in scenes],
        "timeline": timeline_dict,
    }


def record_film_plan_revision(
    db: Session,
    row: Film,
    scenes: list[FilmScene],
    *,
    notes: str = "",
    auto_approve: bool = False,
) -> Commission:
    """Create or bump the film's `Commission` + `CommissionRevision` and compile canonical `Timeline`."""
    timeline_dict = build_film_timeline(scenes, row.style_bible).model_dump(mode="json")
    row.scene_plan = [s.model_dump(mode="json") for s in scenes]
    row.timeline = timeline_dict
    payload = _film_commission_payload(row, scenes, timeline_dict)
    profile = _ensure_commission_channel(db, row.tenant_id, row.channel_profile_id)
    if row.channel_profile_id is None:
        row.channel_profile_id = profile.id
        row.profile_version = profile.version

    now = datetime.now(UTC)
    if row.commission_id is None:
        comm = _create_commission(
            db,
            row.tenant_id,
            profile=profile,
            source_kind="film_plan",
            topic_key=f"film:{str(row.id)[:24]}",
            payload=payload,
        )
        row.commission_id = comm.id
        row.revision = 1
    else:
        comm = db.execute(
            select(Commission).where(Commission.id == row.commission_id, Commission.tenant_id == row.tenant_id)
        ).scalar_one()
        cur_rev = db.execute(
            select(CommissionRevision).where(
                CommissionRevision.commission_id == comm.id,
                CommissionRevision.revision == comm.current_revision,
            )
        ).scalar_one()
        if cur_rev.status == "ready_for_review":
            cur_rev.status = "superseded"
            db.add(
                CommissionDecision(
                    id=uuid.uuid4(),
                    tenant_id=row.tenant_id,
                    commission_id=comm.id,
                    revision=cur_rev.revision,
                    content_hash=cur_rev.content_hash,
                    decision="revise",
                    actor="film_director",
                    notes=notes,
                    changes={"title": row.title},
                    created_at=now,
                )
            )
        next_rev_num = comm.current_revision + 1
        rev_payload = {
            **payload,
            "commission_id": str(comm.id),
            "revision": next_rev_num,
            "revised_from": comm.current_revision,
            "channel_profile_id": str(comm.channel_profile_id),
            "profile_version": comm.profile_version,
        }
        db.add(
            CommissionRevision(
                tenant_id=row.tenant_id,
                commission_id=comm.id,
                revision=next_rev_num,
                status="ready_for_review",
                payload=rev_payload,
                content_hash=content_hash(rev_payload),
                created_at=now,
            )
        )
        comm.current_revision = next_rev_num
        comm.status = "ready_for_review"
        comm.updated_at = now
        row.revision = next_rev_num

    row.status = "awaiting_approval"
    row.updated_at = utcnow()
    db.flush()

    if auto_approve:
        approve_film_via_commissioning(db, row, notes=notes or "auto-approved on fix")
    return comm


def approve_film_via_commissioning(
    db: Session, row: Film, *, actor: str = "api_key", notes: str = ""
) -> dict[str, Any]:
    """Record a real `CommissionDecision(decision='approve')` + `CommissionBrief` for a film plan."""
    if row.commission_id is None:
        raise Conflict("film has no commission revision to approve")
    comm = db.execute(
        select(Commission).where(Commission.id == row.commission_id, Commission.tenant_id == row.tenant_id)
    ).scalar_one()
    rev = db.execute(
        select(CommissionRevision).where(
            CommissionRevision.commission_id == comm.id,
            CommissionRevision.revision == comm.current_revision,
        )
    ).scalar_one()
    svc = CommissioningService(db, actor=actor)
    decision_view, _ = svc.decide(
        row.tenant_id,
        comm.id,
        decision="approve",
        revision=rev.revision,
        content_hash_=rev.content_hash,
        notes=notes,
        changes=None,
    )
    if row.status in ("planning", "awaiting_approval"):
        row.status = "approved"
    row.updated_at = utcnow()
    db.commit()
    db.refresh(row)
    return decision_view


# ---------- Commissioning-backed Shot Reference-Frame Approval Gates ----------


def _valid_png_dimensions(path: Path, expected: tuple[int, int] | None = None) -> tuple[int, int] | None:
    if not path.is_file():
        return None
    try:
        with Image.open(path) as img:
            dims = (img.width, img.height)
    except OSError:
        return None
    if expected is not None and dims != expected:
        return None
    return dims


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def shot_gate_frame_path(data_dir: Path, tenant_id: uuid.UUID, payload: dict[str, Any]) -> Path | None:
    preview_job_id = payload.get("preview_job_id")
    filename = payload.get("frame_filename") or "reference_frame.png"
    if not preview_job_id:
        return None
    return job_dir(data_dir, tenant_id, uuid.UUID(str(preview_job_id))) / str(filename)


def find_matching_shot_gate(
    db: Session,
    data_dir: Path,
    tenant_id: uuid.UUID,
    *,
    shot_id: str,
    spec_sha256: str,
    film_id: str | None = None,
) -> tuple[Commission, CommissionRevision] | None:
    rows = db.execute(
        select(Commission, CommissionRevision)
        .join(
            CommissionRevision,
            (CommissionRevision.commission_id == Commission.id)
            & (CommissionRevision.revision == Commission.current_revision),
        )
        .where(Commission.tenant_id == tenant_id, Commission.topic_key.like("shot:%"))
        .order_by(Commission.updated_at.desc())
    ).all()
    for comm, rev in rows:
        payload = rev.payload or {}
        if payload.get("kind") != "shot_reference_frame":
            continue
        if payload.get("shot_id") != shot_id or payload.get("spec_sha256") != spec_sha256:
            continue
        if film_id is not None and payload.get("film_id") != film_id:
            continue
        fpath = shot_gate_frame_path(data_dir, tenant_id, payload)
        if fpath is not None and fpath.is_file():
            return comm, rev
    return None


def load_shot_gate(
    db: Session, tenant_id: uuid.UUID, gate_id: uuid.UUID
) -> tuple[Commission, CommissionRevision] | None:
    row = db.execute(
        select(Commission, CommissionRevision)
        .join(
            CommissionRevision,
            (CommissionRevision.commission_id == Commission.id)
            & (CommissionRevision.revision == Commission.current_revision),
        )
        .where(Commission.id == gate_id, Commission.tenant_id == tenant_id)
    ).one_or_none()
    if row is None:
        return None
    comm, rev = row
    if (rev.payload or {}).get("kind") != "shot_reference_frame":
        return None
    return comm, rev


def create_shot_gate_commission(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    shot_id: str,
    spec_sha256: str,
    preview_job_id: uuid.UUID,
    frame_path: Path,
    reused_preview: bool,
    film_id: str | None = None,
    channel_profile_id: uuid.UUID | None = None,
    style_id: str = "flat_design",
    scene: dict[str, Any] | None = None,
) -> tuple[Commission, CommissionRevision]:
    dims = _valid_png_dimensions(frame_path)
    if dims is None:
        raise FrameGateError("reference frame render did not produce a valid PNG image")

    profile = _ensure_commission_channel(db, tenant_id, channel_profile_id)
    payload: dict[str, Any] = {
        "kind": "shot_reference_frame",
        "shot_id": shot_id,
        "film_id": film_id,
        "style_id": normalize_style_id(style_id),
        "spec_sha256": spec_sha256,
        "preview_job_id": str(preview_job_id),
        "frame_filename": frame_path.name,
        "frame_sha256": _sha256_file(frame_path),
        "width": dims[0],
        "height": dims[1],
        "reused_preview": reused_preview,
        "scene": scene,
        # Required commissioning brief fields so CommissioningService.decide('approve') works natively:
        "title": f"Shot reference frame {shot_id}",
        "hook": f"Reference frame check for {shot_id}",
        "angle": f"Approve full-resolution frame ({dims[0]}x{dims[1]}) before full render.",
        "format": "reference_frame",
        "production_mode": "animation",
        "target_length_seconds": 1,
        "outline": [f"Verify frame {frame_path.name} ({dims[0]}x{dims[1]})"],
        "visual_plan": [f"Style {style_id}, spec {spec_sha256[:12]}"],
        "asset_requirements": ["graphics:render_scene"],
        "cta": "",
        "estimated_cost_usd": 0.0,
        "evidence_ids": [],
        "evidence_citations": [],
        "confidence": "reference_frame",
        "assumptions": ["Rendered via graphics.render.render_scene; publication_authorized is false."],
    }
    comm = _create_commission(
        db,
        tenant_id,
        profile=profile,
        source_kind="shot_reference_frame",
        topic_key=f"shot:{shot_id[:28]}:{uuid.uuid4().hex[:8]}",
        payload=payload,
    )
    rev = db.execute(
        select(CommissionRevision).where(
            CommissionRevision.commission_id == comm.id,
            CommissionRevision.revision == comm.current_revision,
        )
    ).scalar_one()
    db.commit()
    return comm, rev


def decide_shot_gate(
    db: Session,
    tenant_id: uuid.UUID,
    gate_id: uuid.UUID,
    *,
    decision: Literal["approve", "reject"],
    notes: str = "",
    actor: str = "api_key",
) -> tuple[Commission, CommissionRevision, dict[str, Any]]:
    loaded = load_shot_gate(db, tenant_id, gate_id)
    if loaded is None:
        raise KeyError("reference frame gate not found")
    comm, rev = loaded
    svc = CommissioningService(db, actor=actor)
    dec_view, _ = svc.decide(
        tenant_id,
        comm.id,
        decision=decision,
        revision=rev.revision,
        content_hash_=rev.content_hash,
        notes=notes,
        changes=None,
    )
    db.refresh(comm)
    db.refresh(rev)
    return comm, rev, dec_view


def require_approved_shot_gate(
    db: Session,
    data_dir: Path,
    tenant_id: uuid.UUID,
    *,
    shot_id: str,
    spec_sha256: str,
    film_id: str | None = None,
    skip_frame_gate: bool = False,
) -> tuple[Commission, CommissionRevision] | None:
    if skip_frame_gate:
        return None
    found = find_matching_shot_gate(db, data_dir, tenant_id, shot_id=shot_id, spec_sha256=spec_sha256, film_id=film_id)
    if found is None:
        raise FrameGateError(
            "reference frame gate required: render and approve a full-res test frame first, "
            "or pass skip_frame_gate=true"
        )
    comm, _ = found
    if comm.status != "approved":
        gate_status = _COMMISSION_TO_GATE_STATUS.get(comm.status, comm.status)
        raise FrameGateError(
            f"reference frame {comm.id} is {gate_status}; approve it before full render or pass skip_frame_gate=true"
        )
    return found


def shot_gate_summary(db: Session, comm: Commission, rev: CommissionRevision) -> dict[str, Any]:
    payload = rev.payload or {}
    latest_dec = db.execute(
        select(CommissionDecision)
        .where(
            CommissionDecision.commission_id == comm.id,
            CommissionDecision.revision == rev.revision,
        )
        .order_by(CommissionDecision.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    return {
        "id": str(comm.id),
        "commission_id": str(comm.id),
        "commission_status": comm.status,
        "decision_id": str(latest_dec.id) if latest_dec else None,
        "shot_id": payload.get("shot_id"),
        "film_id": payload.get("film_id"),
        "status": _COMMISSION_TO_GATE_STATUS.get(comm.status, comm.status),
        "spec_sha256": payload.get("spec_sha256"),
        "preview_job_id": payload.get("preview_job_id"),
        "frame_sha256": payload.get("frame_sha256"),
        "width": payload.get("width"),
        "height": payload.get("height"),
        "reused_preview": bool(payload.get("reused_preview", False)),
        "notes": latest_dec.notes if latest_dec else "",
        "approved_at": (latest_dec.created_at.isoformat() if latest_dec and latest_dec.decision == "approve" else None),
        "created_at": comm.created_at.isoformat(),
        "updated_at": comm.updated_at.isoformat(),
        "frame_url": f"/v1/films/shots/{comm.id}/frame",
    }


def default_test_scenes(duration_s: float = 10.0, title: str = "FOCUS") -> list[FilmScene]:
    """Fixed 10-second multi-beat no-voiceover scene list used by style-test and integration tests."""
    scale = max(0.3, duration_s / 10.0)
    return [
        FilmScene(
            id="sc1",
            duration_s=round(3.0 * scale, 2),
            kind="calm",
            visual="Minimalist character stands under a warm streetlamp on a quiet dark stage.",
            camera="locked",
            narrator_text="Day one starts in silence.",
            hud_day=1,
            sfx=["whoosh"],
            has_shadow=True,
        ),
        FilmScene(
            id="sc2",
            duration_s=round(2.5 * scale, 2),
            kind="montage",
            visual="Character sprints forward while city skyline scrolls behind in parallax.",
            camera="parallax_scroll",
            narrator_text="Keep moving past doubt.",
            dialogue_text="Too slow.",
            hud_day=7,
            hud_pop="+10",
            sfx=["pop", "hit"],
            impact_flash=True,
            has_shadow=True,
            prop_label="lantern",
        ),
        FilmScene(
            id="sc3",
            duration_s=round(2.0 * scale, 2),
            kind="closeup",
            visual="Tight close-up on the glowing lantern resting on the floor line.",
            camera="hard_cut_closeup",
            narrator_text="Small sparks compound.",
            hud_day=30,
            hud_pop="30 DAYS",
            sfx=["ui_click", "riser"],
            prop_label="lantern",
        ),
        FilmScene(
            id="sc4",
            duration_s=round(2.5 * scale, 2),
            kind="title_card",
            visual=f"Closing title card revealing {title} letter by letter with wavy accent underline.",
            camera="slow_push_in",
            narrator_text=title,
            dialogue_text="Begin again.",
            sfx=["typewriter"],
        ),
    ]
