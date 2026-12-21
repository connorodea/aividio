"""Scene editor HTTP API (VS-08-004): inspect scenes, create edited child jobs, and query version lineage.

Routes:
  GET  /v1/jobs/{job_id}/scenes    Scene inventory for a succeeded video job
  POST /v1/jobs/{job_id}/scenes    Apply atomic reorder/replace/regenerate ops -> child job (202)
  GET  /v1/jobs/{job_id}/versions  Verified version history for a job and its descendants
"""

from __future__ import annotations

import shutil
import uuid
from collections import deque
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from video_studio.api import (
    DbSession,
    JobOut,
    TenantId,
    _admit_or_429,
    _enqueue_all,
    _finished_timeline,
    _out,
    _owned_job,
    _require_storage,
)
from video_studio.config import get_settings
from video_studio.db import Job, Upload, UploadStatus
from video_studio.observability import audit
from video_studio.providers.base import ProviderError
from video_studio.scene_editor import (
    _LINEAGE_FILENAME,
    _SCENE_VERSIONS_FILENAME,
    MediaProviderSceneGenerator,
    MotionKind,
    ProceduralSceneMediaGenerator,
    RegenerateSceneMediaOp,
    ReorderScenesOp,
    ReplaceSceneMediaOp,
    SceneEditOp,
    SceneEditorConflictError,
    SceneEditorError,
    SceneEditorNotFoundError,
    SceneEditorValidationError,
    SceneEditRequest,
    SceneMediaGenerator,
    SceneVersionTamperError,
    _parse_safe_uuid,
    create_child_scene_edit_job,
    list_scene_edit_versions,
    summarize_scenes,
)
from video_studio.storage import job_dir

router = APIRouter()

# Non-asset pipeline stage artifacts reused by derived scene-edit jobs so run_pipeline jumps straight to render.
_SCENE_EDIT_STAGE_FILES = (
    "script.json",
    "media.json",
    "narration.json",
    "words.json",
    "research.json",
    "verification.json",
    "description.txt",
    "metadata.json",
)


class HttpReplaceSceneMediaOp(BaseModel):
    """HTTP-safe scene replacement op: only tenant-owned upload IDs are accepted (never arbitrary file paths)."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["replace"] = "replace"
    scene_index: int = Field(ge=0)
    upload_id: str = Field(min_length=1, max_length=128)
    motion: MotionKind | None = None


HttpSceneEditOp = Annotated[
    ReorderScenesOp | HttpReplaceSceneMediaOp | RegenerateSceneMediaOp,
    Field(discriminator="op"),
]


class HttpSceneEditRequest(BaseModel):
    """Atomic sequence of scene-level edits applied in order to produce a new child job."""

    model_config = ConfigDict(extra="forbid")

    ops: list[HttpSceneEditOp] = Field(min_length=1, max_length=100)


class SceneOut(BaseModel):
    index: int
    asset_id: str
    kind: Literal["image", "video"]
    path: str
    sha256: str
    start_ms: int
    duration_ms: int
    motion: MotionKind
    provenance: dict[str, Any]
    captions: list[str]


class JobScenesOut(BaseModel):
    job_id: uuid.UUID
    duration_ms: int
    width: int
    height: int
    fps: int
    scenes: list[SceneOut]


class JobVersionOut(BaseModel):
    version_number: int
    job_id: uuid.UUID
    parent_job_id: uuid.UUID | None
    root_job_id: uuid.UUID
    status: str
    edit_summary: list[str]
    reused_asset_ids: list[str]
    created_asset_ids: list[str]
    timeline_sha256: str | None = None
    entry_hash: str | None = None
    prev_entry_hash: str | None = None
    created_at: str


class JobVersionsOut(BaseModel):
    job_id: uuid.UUID
    root_job_id: uuid.UUID
    hash_chain_verified: bool
    versions: list[JobVersionOut]


def _build_scene_generator(
    settings,
    parent: Job,
    tenant_id: uuid.UUID,
    child_id: uuid.UUID,
) -> SceneMediaGenerator:
    """Select the scene regeneration provider from server configuration (offline procedural by default)."""
    if settings.media_provider == "procedural":
        return ProceduralSceneMediaGenerator()
    from video_studio.pipeline import build_providers
    from video_studio.templates import get_template

    opts = parent.options or {}
    providers = build_providers(
        settings,
        get_template(parent.template),
        visuals=opts.get("visuals"),
        tenant_id=tenant_id,
        job_id=child_id,
    )
    return MediaProviderSceneGenerator(providers.media)


def _prevalidate_ops(db: DbSession, tenant_id: uuid.UUID, n_scenes: int, body: HttpSceneEditRequest) -> None:
    """Validate scene indices, reorder permutations, and tenant upload ownership before creating a child job."""
    for op in body.ops:
        if isinstance(op, ReorderScenesOp):
            if len(op.order) != n_scenes or set(op.order) != set(range(n_scenes)):
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"reorder order {op.order} must be a permutation of 0..{n_scenes - 1}",
                )
        elif isinstance(op, HttpReplaceSceneMediaOp):
            if not 0 <= op.scene_index < n_scenes:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"unknown scene_index {op.scene_index} (timeline has {n_scenes} scenes)",
                )
            try:
                uid = _parse_safe_uuid(op.upload_id)
            except SceneEditorNotFoundError as exc:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found") from exc
            upload = db.get(Upload, uid)
            if (
                upload is None
                or upload.tenant_id != tenant_id
                or upload.deleted_at is not None
                or upload.status == UploadStatus.DELETED
            ):
                raise HTTPException(status.HTTP_404_NOT_FOUND, "upload not found")
            if upload.status != UploadStatus.READY:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"upload {uid} is not ready (status: {upload.status.value})",
                )
        elif isinstance(op, RegenerateSceneMediaOp):
            if not 0 <= op.scene_index < n_scenes:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"unknown scene_index {op.scene_index} (timeline has {n_scenes} scenes)",
                )


def _to_domain_request(body: HttpSceneEditRequest) -> SceneEditRequest:
    ops: list[SceneEditOp] = []
    for op in body.ops:
        if isinstance(op, HttpReplaceSceneMediaOp):
            ops.append(ReplaceSceneMediaOp(scene_index=op.scene_index, upload_id=op.upload_id, motion=op.motion))
        else:
            ops.append(op)
    return SceneEditRequest(ops=ops)


def _parent_public_options(parent: Job) -> dict[str, Any]:
    raw = parent.options or {}
    return {k: v for k, v in raw.items() if not str(k).startswith("_") and k != "scene_edit"}


@router.get("/v1/jobs/{job_id}/scenes", response_model=JobScenesOut)
def get_job_scenes(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> JobScenesOut:
    """List the ordered visual scenes, assets, timings, and scene-local captions of a finished job."""
    parent, tl = _finished_timeline(db, tenant_id, job_id)
    try:
        scenes = [SceneOut(**row) for row in summarize_scenes(tl)]
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return JobScenesOut(
        job_id=parent.id,
        duration_ms=tl.duration_ms,
        width=tl.width,
        height=tl.height,
        fps=tl.fps,
        scenes=scenes,
    )


@router.post("/v1/jobs/{job_id}/scenes", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut)
def edit_job_scenes(
    job_id: uuid.UUID,
    body: HttpSceneEditRequest,
    tenant_id: TenantId,
    db: DbSession,
) -> JobOut:
    """Reorder scenes, replace a scene with an uploaded asset, or regenerate a scene from a prompt as a child job."""
    _require_storage()
    parent, tl = _finished_timeline(db, tenant_id, job_id)
    n_scenes = len(tl.visuals())
    if n_scenes == 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "job timeline has no visual scenes")
    _prevalidate_ops(db, tenant_id, n_scenes, body)
    _admit_or_429(db, tenant_id)

    settings = get_settings()
    parent_dir = job_dir(settings.data_dir, tenant_id, parent.id)
    child = Job(
        tenant_id=tenant_id,
        topic=parent.topic,
        template=parent.template,
        kind=parent.kind,
        source_job_id=parent.id,
        options=_parent_public_options(parent) or None,
    )
    db.add(child)
    db.flush()
    child_dir = job_dir(settings.data_dir, tenant_id, child.id)

    domain_req = _to_domain_request(body)
    needs_regen = any(isinstance(op, RegenerateSceneMediaOp) for op in domain_req.ops)
    generator = _build_scene_generator(settings, parent, tenant_id, child.id) if needs_regen else None

    try:
        res = create_child_scene_edit_job(
            parent_job_dir=parent_dir,
            child_job_dir=child_dir,
            storage_root=settings.data_dir,
            request=domain_req,
            parent_job_id=parent.id,
            child_job_id=child.id,
            db=db,
            tenant_id=tenant_id,
            generator=generator,
            render_output=False,
            settings=settings,
            extra_reuse_files=_SCENE_EDIT_STAGE_FILES,
            strict_ready_conflict=True,
            write_db_job=False,
        )
    except SceneEditorNotFoundError as exc:
        shutil.rmtree(child_dir, ignore_errors=True)
        db.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except SceneEditorConflictError as exc:
        shutil.rmtree(child_dir, ignore_errors=True)
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except SceneVersionTamperError as exc:
        shutil.rmtree(child_dir, ignore_errors=True)
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except (SceneEditorValidationError, ValueError) as exc:
        shutil.rmtree(child_dir, ignore_errors=True)
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except ProviderError as exc:
        shutil.rmtree(child_dir, ignore_errors=True)
        db.rollback()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except SceneEditorError as exc:
        shutil.rmtree(child_dir, ignore_errors=True)
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except Exception:
        shutil.rmtree(child_dir, ignore_errors=True)
        db.rollback()
        raise

    scene_edit_meta = {
        "version_number": res.version_entry.version_number,
        "parent_job_id": res.parent_job_id,
        "root_job_id": res.root_job_id,
        "edit_summary": list(res.version_entry.edit_summary),
        "reused_asset_ids": list(res.reused_asset_ids),
        "created_asset_ids": list(res.created_asset_ids),
        "timeline_sha256": res.version_entry.timeline_sha256,
        "entry_hash": res.version_entry.entry_hash,
    }
    child.options = {**_parent_public_options(parent), "scene_edit": scene_edit_meta}
    db.commit()
    _enqueue_all(db, [child])
    audit(
        "job.scenes_edited",
        job_id=str(child.id),
        source_job_id=str(parent.id),
        root_job_id=res.root_job_id,
        version_number=res.version_entry.version_number,
        ops=len(body.ops),
        reused_assets=len(res.reused_asset_ids),
        created_assets=len(res.created_asset_ids),
    )
    db.refresh(child)
    return _out(child)


def _walk_db_lineage(db: DbSession, tenant_id: uuid.UUID, job: Job) -> tuple[Job, list[Job]]:
    """Find the tenant-owned root ancestor and all tenant-owned descendant jobs in creation order."""
    seen_up: set[uuid.UUID] = {job.id}
    root = job
    while root.source_job_id is not None and root.source_job_id not in seen_up:
        parent = db.scalar(select(Job).where(Job.id == root.source_job_id, Job.tenant_id == tenant_id))
        if parent is None:
            break
        seen_up.add(parent.id)
        root = parent

    family: dict[uuid.UUID, Job] = {root.id: root}
    queue: deque[uuid.UUID] = deque([root.id])
    while queue:
        pid = queue.popleft()
        children = db.scalars(
            select(Job).where(Job.tenant_id == tenant_id, Job.source_job_id == pid).order_by(Job.created_at.asc())
        ).all()
        for child in children:
            if child.id not in family:
                family[child.id] = child
                queue.append(child.id)
    ordered = sorted(family.values(), key=lambda j: (j.id != root.id, j.created_at))
    return root, ordered


@router.get("/v1/jobs/{job_id}/versions", response_model=JobVersionsOut)
def get_job_versions(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> JobVersionsOut:
    """Return the ordered version history for a job and its child edits, verifying the scene hash chain."""
    job = _owned_job(db, tenant_id, job_id)
    settings = get_settings()
    jdir = job_dir(settings.data_dir, tenant_id, job.id)

    has_manifest = (jdir / _LINEAGE_FILENAME).is_file() or (jdir / _SCENE_VERSIONS_FILENAME).is_file()
    if has_manifest:
        try:
            entries = list_scene_edit_versions(jdir, storage_root=settings.data_dir)
        except SceneVersionTamperError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        except SceneEditorNotFoundError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found") from exc

        entry_uuids = [uuid.UUID(e.job_id) for e in entries]
        db_jobs = {
            row.id: row
            for row in db.scalars(select(Job).where(Job.tenant_id == tenant_id, Job.id.in_(entry_uuids))).all()
        }
        versions: list[JobVersionOut] = []
        for entry in entries:
            e_uuid = uuid.UUID(entry.job_id)
            row = db_jobs.get(e_uuid)
            versions.append(
                JobVersionOut(
                    version_number=entry.version_number,
                    job_id=e_uuid,
                    parent_job_id=uuid.UUID(entry.parent_job_id) if entry.parent_job_id else None,
                    root_job_id=uuid.UUID(entry.root_job_id),
                    status=row.status.value if row is not None else "unknown",
                    edit_summary=list(entry.edit_summary),
                    reused_asset_ids=list(entry.reused_asset_ids),
                    created_asset_ids=list(entry.created_asset_ids),
                    timeline_sha256=entry.timeline_sha256,
                    entry_hash=entry.entry_hash,
                    prev_entry_hash=entry.prev_entry_hash,
                    created_at=entry.created_at,
                )
            )
        return JobVersionsOut(
            job_id=job.id,
            root_job_id=uuid.UUID(entries[0].root_job_id),
            hash_chain_verified=True,
            versions=versions,
        )

    root, family = _walk_db_lineage(db, tenant_id, job)
    root_dir = job_dir(settings.data_dir, tenant_id, root.id)
    if len(family) == 1 and (root_dir / "timeline.json").is_file():
        try:
            entries = list_scene_edit_versions(root_dir, storage_root=settings.data_dir)
        except SceneVersionTamperError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        v1 = entries[0]
        return JobVersionsOut(
            job_id=job.id,
            root_job_id=root.id,
            hash_chain_verified=True,
            versions=[
                JobVersionOut(
                    version_number=1,
                    job_id=root.id,
                    parent_job_id=None,
                    root_job_id=root.id,
                    status=root.status.value,
                    edit_summary=list(v1.edit_summary),
                    reused_asset_ids=list(v1.reused_asset_ids),
                    created_asset_ids=list(v1.created_asset_ids),
                    timeline_sha256=v1.timeline_sha256,
                    entry_hash=v1.entry_hash,
                    prev_entry_hash=v1.prev_entry_hash,
                    created_at=root.created_at.isoformat(),
                )
            ],
        )

    db_versions: list[JobVersionOut] = []
    for idx, member in enumerate(family, start=1):
        meta = (member.options or {}).get("scene_edit") if isinstance(member.options, dict) else None
        if isinstance(meta, dict):
            summary = list(meta.get("edit_summary") or [])
            reused = list(meta.get("reused_asset_ids") or [])
            created = list(meta.get("created_asset_ids") or [])
            tl_sha = meta.get("timeline_sha256")
            entry_hash = meta.get("entry_hash")
        else:
            summary = ["initial"] if member.id == root.id else ["derived"]
            reused, created, tl_sha, entry_hash = [], [], None, None
        db_versions.append(
            JobVersionOut(
                version_number=idx,
                job_id=member.id,
                parent_job_id=member.source_job_id,
                root_job_id=root.id,
                status=member.status.value,
                edit_summary=summary,
                reused_asset_ids=reused,
                created_asset_ids=created,
                timeline_sha256=tl_sha,
                entry_hash=entry_hash,
                prev_entry_hash="GENESIS" if idx == 1 else None,
                created_at=member.created_at.isoformat(),
            )
        )
    return JobVersionsOut(
        job_id=job.id,
        root_job_id=root.id,
        hash_chain_verified=False,
        versions=db_versions,
    )
