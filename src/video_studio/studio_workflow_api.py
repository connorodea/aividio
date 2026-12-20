"""Tenant-scoped six-stage editing artifacts and human review for Studio projects."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import re
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Response, status
from PIL import Image
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio import caption_styles, edit_ops
from video_studio.api import DbSession, JobOut, TenantId
from video_studio.config import get_settings
from video_studio.db import (
    Job,
    JobStatus,
    StudioEditingPreview,
    StudioEditingWorkflow,
    StudioProject,
    Upload,
    UploadStatus,
    utcnow,
)
from video_studio.director import measure
from video_studio.observability import audit
from video_studio.storage import job_dir
from video_studio.studio import editing_workflow as wf
from video_studio.studio import textedit, transcript
from video_studio.studio_api import owned_project, queue

router = APIRouter()
_PREVIEW_LIMIT = 2 * 1024 * 1024
_JSON_LIMIT = 32 * 1024 * 1024


class StageOut(BaseModel):
    stage: str
    state: Literal["pending", "blocked", "stale", "needs_review", "complete", "approved"]
    record: dict | None
    previews: list[dict] = Field(default_factory=list)


class WorkflowOut(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    brief: str
    revision: int
    stages: list[StageOut]
    next_action: str
    publication_authorized: Literal[False] = False


def _workflow(db: Session, tenant_id: uuid.UUID, project_id: uuid.UUID, *, lock: bool = False) -> StudioEditingWorkflow:
    query = select(StudioEditingWorkflow).where(
        StudioEditingWorkflow.tenant_id == tenant_id, StudioEditingWorkflow.project_id == project_id
    )
    row = db.execute(query.with_for_update() if lock else query).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "editing workflow not found")
    return row


def _states(row: StudioEditingWorkflow, project, db: Session, *, lock_media: bool = False) -> list[dict]:
    try:
        if not isinstance(row.stages, dict):
            raise ValueError("saved workflow history is invalid")
        states = wf.stage_states(row.stages, wf.project_fingerprint(project), row.brief)
        media = states[4]
        if media["record"] and media["state"] == "complete":
            try:
                _media_project(db, row.tenant_id, project, media["record"]["artifact"]["evidence"], lock=lock_media)
            except HTTPException:
                media["state"] = "stale"
                states[5]["state"] = "stale" if states[5]["record"] else "blocked"
        return states
    except (TypeError, ValueError, KeyError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "saved editing workflow is invalid") from exc


def _out(row: StudioEditingWorkflow, project, db: Session) -> WorkflowOut:
    stages = _states(row, project, db)
    for stage in stages:
        record = stage["record"]
        stage["previews"] = [
            {
                **preview,
                "url": (
                    f"/v1/studio/projects/{project.id}/editing-workflow/previews/{record['sha256']}/{preview['name']}"
                ),
            }
            for preview in (record["artifact"].get("previews", []) if record else [])
        ]
    pending = next((s for s in stages if s["state"] not in ("complete", "approved")), None)
    action = "complete"
    if pending:
        action = f"review_{pending['stage']}" if pending["state"] == "needs_review" else pending["stage"]
    return WorkflowOut(
        id=row.id, project_id=project.id, brief=row.brief, revision=row.revision, stages=stages, next_action=action
    )


def start_workflow(project_id: uuid.UUID, body: wf.StartWorkflow, tenant_id: uuid.UUID, db: Session) -> WorkflowOut:
    project = owned_project(db, tenant_id, project_id, lock=True)
    query = select(StudioEditingWorkflow).where(StudioEditingWorkflow.project_id == project_id).with_for_update()
    row = db.execute(query).scalar_one_or_none()
    if row is None:
        if body.expected_revision != 0:
            raise HTTPException(status.HTTP_409_CONFLICT, "workflow revision changed")
        row = StudioEditingWorkflow(tenant_id=tenant_id, project_id=project_id, brief=body.brief, stages={})
        db.add(row)
        db.flush()
    elif row.tenant_id != tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "editing workflow not found")
    elif body.brief != row.brief:
        if body.expected_revision != row.revision:
            raise HTTPException(status.HTTP_409_CONFLICT, "workflow revision changed")
        row.brief, row.revision = body.brief, row.revision + 1
        row.updated_at = utcnow()
    db.commit()
    return _out(row, project, db)


@router.put("/v1/studio/projects/{project_id}/editing-workflow", response_model=WorkflowOut)
def put_workflow(project_id: uuid.UUID, body: wf.StartWorkflow, tenant_id: TenantId, db: DbSession) -> WorkflowOut:
    """Start or revise the brief. A changed brief makes old stage artifacts stale."""
    return start_workflow(project_id, body, tenant_id, db)


def get_workflow(project_id: uuid.UUID, tenant_id: uuid.UUID, db: Session) -> WorkflowOut:
    project = owned_project(db, tenant_id, project_id)
    return _out(_workflow(db, tenant_id, project_id), project, db)


@router.get("/v1/studio/projects/{project_id}/editing-workflow", response_model=WorkflowOut)
def read_workflow(project_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> WorkflowOut:
    return get_workflow(project_id, tenant_id, db)


def _file(settings, tenant_id: uuid.UUID, job_id: uuid.UUID, name: str) -> Path:
    """Read only fixed, server-owned job filenames, fetching them from S3 if needed."""
    if name not in {"output.mp4", "cut.json", "transcript.json"}:
        raise ValueError("unsupported workflow file")
    path = job_dir(settings.data_dir, tenant_id, job_id) / name
    if not path.is_file() and settings.storage_backend == "s3":
        from video_studio.objectstore import from_settings, object_key

        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            from_settings(settings).get_file(object_key(tenant_id, job_id, name), path)
        except Exception as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, "the render files are not available") from exc
    if not path.is_file():
        raise HTTPException(status.HTTP_409_CONFLICT, "the render files are not available")
    return path


def _hash_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _json_file(path: Path) -> dict:
    try:
        if path.stat().st_size > _JSON_LIMIT:
            raise ValueError("file too large")
        result = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(result, dict):
            raise ValueError("not an object")
        return result
    except (OSError, ValueError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "the render's edit evidence is invalid") from exc


def _media_project(
    db: Session, tenant_id: uuid.UUID, parent, evidence: dict, *, verify_file: bool = False, lock: bool = False
):
    """Resolve a clean-audio child without accepting edits or media from another project."""
    cleanup_id = evidence.get("cleanup_job_id")
    if not cleanup_id:
        if evidence.get("project_id") != str(parent.id):
            raise HTTPException(status.HTTP_409_CONFLICT, "the media render belongs to a different project")
        return parent
    try:
        cleanup_uuid = uuid.UUID(cleanup_id)
        child_uuid = uuid.UUID(evidence["project_id"])
        if lock:
            # Refresh under row locks after locking the parent and workflow. A cached child is not evidence.
            cleanup = db.scalar(
                select(Job).where(Job.id == cleanup_uuid).with_for_update().execution_options(populate_existing=True)
            )
            child = db.scalar(
                select(StudioProject)
                .where(StudioProject.id == child_uuid)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        else:
            cleanup = db.get(Job, cleanup_uuid, populate_existing=True)
            child = db.get(StudioProject, child_uuid, populate_existing=True)
        checksum = evidence["cleanup_sha256"]
        if (
            cleanup is None
            or cleanup.tenant_id != tenant_id
            or cleanup.kind != "studio_cleanup"
            or cleanup.status != JobStatus.SUCCEEDED
            or cleanup.purged_at is not None
            or (cleanup.options or {}).get("project_id") != str(parent.id)
            or (cleanup.result or {}).get("parent_project_id") != str(parent.id)
            or (cleanup.result or {}).get("project_id") != evidence["project_id"]
            or (cleanup.result or {}).get("file") != "output.mp4"
            or (cleanup.result or {}).get("sha256") != checksum
            or not isinstance(checksum, str)
            or len(checksum) != 64
            or child is None
            or child.tenant_id != tenant_id
            or child.deleted_at is not None
            or child.source_job_id != cleanup.id
            or child.transcript != parent.transcript
            or child.edl != parent.edl
            or (not parent.edl and child.duration_ms != parent.duration_ms)
            or wf.project_fingerprint(child) != evidence["project_hash"]
        ):
            raise ValueError("cleaned project changed")
        if verify_file and _hash_file(_file(get_settings(), tenant_id, cleanup.id, "output.mp4")) != checksum:
            raise ValueError("cleaned media changed")
        return child
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "the cleaned audio project or its source changed") from exc


def _cleanup_evidence(
    db: Session, tenant_id: uuid.UUID, parent, cleanup_id: uuid.UUID, *, verify_file: bool = True
) -> dict:
    job = db.get(Job, cleanup_id)
    try:
        child_id = uuid.UUID((job.result or {})["project_id"]) if job else None
        child = db.get(StudioProject, child_id) if child_id else None
        if child is None:
            raise ValueError("missing cleaned project")
        evidence = {
            "cleanup_job_id": str(cleanup_id),
            "cleanup_sha256": (job.result or {}).get("sha256"),
            "project_id": str(child.id),
            "project_hash": wf.project_fingerprint(child),
        }
        _media_project(db, tenant_id, parent, evidence, verify_file=verify_file, lock=True)
        return evidence
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "a finished audio cleanup of this project is required") from exc


def _validate_render_effects(options: dict, result: dict) -> None:
    """Do not treat a render from an older worker that ignored requested effects as complete."""
    try:
        requested = options.get("broll") or []
        rendered = result.get("broll") or []
        expected_clips = sorted(
            (item["asset_name"], item["start_ms"], item["end_ms"], item["layout"]) for item in requested
        )
        actual_clips = sorted((item["name"], item["start_ms"], item["end_ms"], item["layout"]) for item in rendered)
        if expected_clips != actual_clips or any(
            not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) for item in rendered
        ):
            raise ValueError("B-roll receipt differs")
        for item in rendered:
            binding = item["metadata_binding"]
            if binding == "asset-sha256":
                if not re.fullmatch(r"[0-9a-f]{64}", item["metadata_sha256"]):
                    raise ValueError("missing bound metadata")
            elif binding != "legacy-unverified" or item.get("license") is not None or item.get("author") is not None:
                raise ValueError("unverified metadata attributed to clip")
        soundtrack = options.get("soundtrack")
        mixed = result.get("audio_effects")
        if soundtrack:
            if not isinstance(mixed, dict):
                raise ValueError("missing soundtrack receipt")
            music = mixed.get("music")
            if soundtrack.get("music_id"):
                if not music or (
                    music["asset_id"] != soundtrack["music_id"]
                    or music["gain_db"] != soundtrack["music_gain_db"]
                    or music["duck"] != soundtrack["duck"]
                ):
                    raise ValueError("music receipt differs")
            elif music:
                raise ValueError("unexpected music")
            cues = mixed.get("cues") or []
            expected_cues = [(item["asset_id"], item["start_ms"], item["gain_db"]) for item in soundtrack["cues"]]
            actual_cues = [(item["asset_id"], item["start_ms"], item["gain_db"]) for item in cues]
            asset_ids = {item[0] for item in expected_cues} | ({soundtrack["music_id"]} if music else set())
            assets = mixed["assets"]
            if (
                expected_cues != actual_cues
                or set(assets) != asset_ids
                or any(not re.fullmatch(r"[0-9a-f]{64}", assets[asset_id]["sha256"]) for asset_id in asset_ids)
            ):
                raise ValueError("sound-effect receipt differs")
        elif mixed:
            raise ValueError("unexpected soundtrack")
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "the render's effects do not match its request") from exc


def _render_evidence(db: Session, tenant_id: uuid.UUID, project, job_id: uuid.UUID) -> tuple[dict, Path]:
    """Bind a finished render to this project's present transcript, cut and actual output bytes."""
    job = db.get(Job, job_id)
    if (
        job is None
        or job.tenant_id != tenant_id
        or job.purged_at is not None
        or job.kind != "studio_render"
        or job.status != JobStatus.SUCCEEDED
        or (job.options or {}).get("project_id") != str(project.id)
        or (job.result or {}).get("project_id") != str(project.id)
        or (job.result or {}).get("file") != "output.mp4"
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "a finished render of this project is required")
    if not project.transcript or not project.duration_ms:
        raise HTTPException(status.HTTP_409_CONFLICT, "the project needs a transcript")
    _validate_render_effects(job.options or {}, job.result or {})
    edl = edit_ops.Edl.from_json(project.edl) if project.edl else textedit.whole(project.duration_ms)
    settings = get_settings()
    saved_cut = _json_file(_file(settings, tenant_id, job.id, "cut.json"))
    saved_transcript = _json_file(_file(settings, tenant_id, job.id, "transcript.json"))
    expected_transcript = json.loads(
        transcript.render(transcript.Transcript.from_json(project.transcript), "json", edl)[0]
    )
    if saved_cut != edl.to_json() or saved_transcript != expected_transcript:
        raise HTTPException(status.HTTP_409_CONFLICT, "the render is from a different cut or transcript")
    path = _file(settings, tenant_id, job.id, "output.mp4")
    actual = _hash_file(path)
    if actual != (job.result or {}).get("sha256"):
        raise HTTPException(status.HTTP_409_CONFLICT, "the rendered video changed after the job finished")
    return {
        "job_id": str(job.id),
        "project_id": str(project.id),
        "sha256": actual,
        "duration_ms": edl.duration_ms,
        "caption_style": (job.result or {}).get("captions"),
        "editing_look_sha256": (job.result or {}).get("editing_look_sha256"),
        "caption_style_spec_sha256": (job.result or {}).get("caption_style_spec_sha256"),
        "normalize": bool((job.options or {}).get("normalize", True)),
        "cleanup_source_sha256": (job.result or {}).get("cleanup_source_sha256"),
        "audio_effects": (job.result or {}).get("audio_effects"),
        "broll": (job.result or {}).get("broll") or [],
    }, path


def _previews(
    path: Path, duration_ms: int, samples: list[tuple[str, str]], style: caption_styles.CaptionStyleSpec | None
) -> list[dict]:
    """Produce bounded previews from fresh frames of the verified render."""
    if duration_ms <= 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "the render has no duration")
    times = [max(0.0, min(duration_ms / 1000 - 0.05, duration_ms / 1000 * part)) for part in (0.15, 0.5, 0.85)]
    try:
        with tempfile.TemporaryDirectory(prefix="vs-edit-preview-") as directory:
            frames = measure.sample_frames(path, times, Path(directory), width=360)
            if len(frames) != len(samples):
                raise ValueError("missing sampled frame")
            result = []
            for (name, words), frame, time_s in zip(samples, frames, times, strict=True):
                if not frame.is_file() or frame.stat().st_size == 0:
                    raise ValueError("empty sampled frame")
                with Image.open(frame) as image:
                    image.load()
                    base = image.convert("RGBA")
                if style:
                    spec = style
                    parts = words.split()[: spec.words_per_page]
                    timed = tuple(edit_ops.Word(word, n * 300, n * 300 + 280) for n, word in enumerate(parts))
                    page = caption_styles.Page(timed, 0, 2000)
                    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
                    caption_styles.draw_page(overlay, page, spec, (len(timed) - 1) * 300 + 200, *base.size)
                    base = Image.alpha_composite(base, overlay)
                out = io.BytesIO()
                base.convert("RGB").save(out, format="PNG", optimize=True)
                content = out.getvalue()
                if not content or len(content) > _PREVIEW_LIMIT:
                    raise ValueError("preview size outside limit")
                result.append(
                    {
                        "name": name,
                        "time_ms": round(time_s * 1000),
                        "content": content,
                        "sha256": hashlib.sha256(content).hexdigest(),
                    }
                )
            return result
    except (OSError, ValueError, measure.MeasureError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "a fresh preview frame could not be made") from exc


def approved_caption_spec(
    db: Session, tenant_id: uuid.UUID, render_project, workflow_project_id: uuid.UUID, look_hash: str
) -> dict:
    """Freeze the exact reviewed caption profile into a render job, including cleanup-child renders."""
    parent = owned_project(db, tenant_id, workflow_project_id, lock=True)
    row = _workflow(db, tenant_id, parent.id, lock=True)
    state = _states(row, parent, db)[2]
    record = state["record"]
    if state["state"] != "approved" or record is None or record["sha256"] != look_hash:
        raise HTTPException(status.HTTP_409_CONFLICT, "the requested look is not currently approved")
    if render_project.id != parent.id:
        if render_project.source_job_id is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "the render project is not this project's audio cleanup")
        cleanup = _cleanup_evidence(db, tenant_id, parent, render_project.source_job_id, verify_file=False)
        if cleanup["project_id"] != str(render_project.id):
            raise HTTPException(status.HTTP_409_CONFLICT, "the render project is not this project's audio cleanup")
    try:
        evidence = record["artifact"]["evidence"]
        spec = caption_styles.CaptionStyleSpec.model_validate(evidence["caption_style_spec"])
        if wf.digest(spec.model_dump(mode="json")) != evidence["caption_style_spec_sha256"]:
            raise ValueError("profile changed")
        beats = _states(row, parent, db)[1]["record"]["artifact"]["payload"]["beats"]
        return {"spec": spec.model_dump(mode="json"), "sha256": evidence["caption_style_spec_sha256"], "beats": beats}
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "the approved caption profile is invalid") from exc


def validate_broll_plan(placements: list[dict], beats: list[dict]) -> None:
    """Every cutaway must fit a beat that explains why an image belongs there."""
    try:
        for clip in placements:
            if not any(
                beat["start_ms"] <= clip["start_ms"] < clip["end_ms"] <= beat["end_ms"]
                and beat.get("graphic_reason", "").strip()
                for beat in beats
            ):
                raise ValueError("missing beat rationale")
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "each B-roll placement needs a matching beat rationale") from exc


def _stage_artifact(db: Session, tenant_id: uuid.UUID, project, states: list[dict], body: wf.StageInput):
    payload = body.model_dump(mode="json", exclude={"expected_revision"})
    checks, unverified, previews = [], [], []
    evidence = {}
    if isinstance(body, wf.CutStage):
        evidence, _ = _render_evidence(db, tenant_id, project, body.render_job_id)
        checks = ["render_job_succeeded", "current_cut_and_transcript_match", "output_sha256_verified"]
        unverified = ["visual_review", "audio_listening", "lip_sync"]
    elif isinstance(body, wf.BeatPlanStage):
        if not project.transcript or not project.duration_ms:
            raise HTTPException(status.HTTP_409_CONFLICT, "the project needs a transcript")
        edl = edit_ops.Edl.from_json(project.edl) if project.edl else textedit.whole(project.duration_ms)
        words = transcript.Transcript.from_json(project.transcript).words
        try:
            wf.validate_beats(body.beats, transcript.edited_words(edl, words), edl.duration_ms)
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        checks = ["beat_times_and_source_words", "displayed_digits_match_selected_words"]
        unverified = ["editorial_judgment", "claims_and_list_counts"]
    elif isinstance(body, wf.LookStage):
        if not caption_styles.is_known_style(body.caption_style):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "unknown caption style")
        for upload_id in body.reference_upload_ids:
            upload = db.get(Upload, upload_id)
            if upload is None or upload.tenant_id != tenant_id or upload.status != UploadStatus.READY:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "reference upload not found or not ready")
        cut_id = uuid.UUID(states[0]["record"]["artifact"]["evidence"]["job_id"])
        evidence, path = _render_evidence(db, tenant_id, project, cut_id)
        spec = wf.caption_spec(body.caption_style, body.caption_profile)
        evidence["caption_style_spec"] = spec.model_dump(mode="json")
        evidence["caption_style_spec_sha256"] = wf.digest(evidence["caption_style_spec"])
        previews = _previews(
            path,
            evidence["duration_ms"],
            [("title", body.title_sample), ("number", body.number_sample), ("list", body.list_sample)],
            spec,
        )
        if _hash_file(path) != evidence["sha256"]:
            raise HTTPException(status.HTTP_409_CONFLICT, "the rendered video changed during preview")
        checks = ["three_fresh_frames", "caption_profile_samples"]
        unverified = ["style_reference_interpretation", "graphic_design_beyond_captions"]
        if evidence["caption_style"]:
            unverified.append("existing_caption_layer_in_preview")
    elif isinstance(body, wf.MotionStage):
        evidence, _ = _render_evidence(db, tenant_id, project, body.sample_job_id)
        validate_broll_plan(evidence["broll"], states[1]["record"]["artifact"]["payload"]["beats"])
        look = states[2]["record"]["artifact"]["payload"]
        look_record = states[2]["record"]
        if (
            evidence["caption_style"] != look["caption_style"]
            or evidence["editing_look_sha256"] != look_record["sha256"]
            or evidence["caption_style_spec_sha256"] != look_record["artifact"]["evidence"]["caption_style_spec_sha256"]
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, "the sample must use the approved caption profile")
        if caption_styles.get_style(look["caption_style"]).animation == "static":
            raise HTTPException(status.HTTP_409_CONFLICT, "the motion sample needs an animated caption style")
        checks = ["sample_render_succeeded", "approved_caption_style", "output_sha256_verified"]
        unverified = ["motion_review", "graphics_beyond_caption_animation"]
    elif isinstance(body, wf.MediaSoundStage):
        cleanup = _cleanup_evidence(db, tenant_id, project, body.cleanup_job_id) if body.cleanup_job_id else None
        render_project = _media_project(db, tenant_id, project, cleanup, lock=True) if cleanup else project
        evidence, _ = _render_evidence(db, tenant_id, render_project, body.render_job_id)
        validate_broll_plan(evidence["broll"], states[1]["record"]["artifact"]["payload"]["beats"])
        if cleanup:
            if evidence["cleanup_source_sha256"] != cleanup["cleanup_sha256"]:
                raise HTTPException(status.HTTP_409_CONFLICT, "the render did not use the verified audio cleanup")
            evidence.update(cleanup)
        look = states[2]["record"]["artifact"]["payload"]
        look_record = states[2]["record"]
        if (
            evidence["caption_style"] != look["caption_style"]
            or evidence["editing_look_sha256"] != look_record["sha256"]
            or evidence["caption_style_spec_sha256"] != look_record["artifact"]["evidence"]["caption_style_spec_sha256"]
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, "the render must use the approved caption profile")
        checks = ["render_succeeded", "output_sha256_verified"]
        if cleanup:
            checks.append("cleaned_audio_source_verified")
        if evidence["audio_effects"]:
            checks.append("music_and_sound_effects_mixed")
        unverified = ["sound_design_judgment", "audio_listening"]
        if evidence["broll"]:
            checks.append("tenant_broll_composited_and_hashed")
            unverified.extend(["broll_visual_relevance", "broll_license_attestation", "broll_in_timeline_exports"])
    else:
        assert isinstance(body, wf.QAStage)
        media = states[4]["record"]["artifact"]["evidence"]
        if str(body.render_job_id) != media["job_id"]:
            raise HTTPException(status.HTTP_409_CONFLICT, "QA must use the media stage's render")
        render_project = _media_project(db, tenant_id, project, media, verify_file=True, lock=True)
        evidence, path = _render_evidence(db, tenant_id, render_project, body.render_job_id)
        if evidence["sha256"] != media["sha256"]:
            raise HTTPException(status.HTTP_409_CONFLICT, "the media-stage render changed")
        if media.get("cleanup_job_id"):
            if evidence["cleanup_source_sha256"] != media["cleanup_sha256"]:
                raise HTTPException(status.HTTP_409_CONFLICT, "the rendered audio source changed")
            evidence.update({key: media[key] for key in ("cleanup_job_id", "cleanup_sha256", "project_hash")})
        try:
            report = measure.measure(path).to_dict()
        except measure.MeasureError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, "the render could not be measured") from exc
        # JSON cannot safely represent non-finite loudness (for example a silent track).
        import math

        if not math.isfinite(report["loudness_lufs"]):
            report["loudness_lufs"] = None
        evidence["measurements"] = report
        previews = _previews(path, evidence["duration_ms"], [("start", ""), ("middle", ""), ("end", "")], None)
        if _hash_file(path) != evidence["sha256"]:
            raise HTTPException(status.HTTP_409_CONFLICT, "the rendered video changed during QA")
        checks = ["output_sha256_verified", "sampled_frames", "loudness_black_and_frozen_measurements"]
        unverified = ["visual_review", "audio_listening", "lip_sync", "full_decode", "audio_video_stream_alignment"]
    preview_info = [{key: item[key] for key in ("name", "time_ms", "sha256")} for item in previews]
    return {
        "payload": payload,
        "evidence": evidence,
        "checks": checks,
        "unverified": unverified,
        "previews": preview_info,
    }, previews


def record_stage(
    project_id: uuid.UUID,
    body: wf.StageInput,
    tenant_id: uuid.UUID,
    db: Session,
    idempotency_key: str | None = None,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> WorkflowOut:
    project = owned_project(db, tenant_id, project_id, lock=True)
    row = _workflow(db, tenant_id, project_id, lock=True)
    request_hash = wf.digest(body.model_dump(mode="json"))
    if not isinstance(row.stages, dict):
        raise HTTPException(status.HTTP_409_CONFLICT, "saved editing workflow is invalid")
    for stage_name, records in row.stages.items():
        if not isinstance(records, list):
            raise HTTPException(status.HTTP_409_CONFLICT, "saved editing workflow is invalid")
        for old in records:
            if not isinstance(old, dict):
                raise HTTPException(status.HTTP_409_CONFLICT, "saved editing workflow is invalid")
            replays = old.get("replays", {})
            if not isinstance(replays, dict):
                raise HTTPException(status.HTTP_409_CONFLICT, "saved editing workflow is invalid")
            original = bool(idempotency_key and old.get("idempotency_key") == idempotency_key)
            saved_hash = old.get("request_hash") if original else replays.get(idempotency_key)
            if idempotency_key and saved_hash is not None:
                if saved_hash != request_hash:
                    raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key reused with a different stage")
                # A worker retry must never report a newer artifact or approval as its own result.
                expected_current_revision = body.expected_revision + int(original)
                if stage_name != body.stage or old is not records[-1] or row.revision != expected_current_revision:
                    raise HTTPException(status.HTTP_409_CONFLICT, "the saved stage job was superseded")
                return _out(row, project, db)
    if body.expected_revision != row.revision:
        raise HTTPException(status.HTTP_409_CONFLICT, "workflow revision changed")
    states = _states(row, project, db, lock_media=True)
    index = wf.STAGES.index(body.stage)
    if any(s["state"] not in ("complete", "approved") for s in states[:index]):
        raise HTTPException(status.HTTP_409_CONFLICT, "complete and approve the preceding stages first")
    prior = states[index - 1]["record"]["sha256"] if index else None
    if is_cancelled():
        from video_studio.pipeline import Cancelled

        raise Cancelled(body.stage)
    artifact, previews = _stage_artifact(db, tenant_id, project, states, body)
    if is_cancelled():
        from video_studio.pipeline import Cancelled

        raise Cancelled(body.stage)
    record = {
        "stage": body.stage,
        "project_hash": wf.project_fingerprint(project),
        "brief_hash": wf.digest(row.brief),
        "previous_hash": prior,
        "artifact": artifact,
    }
    record["sha256"] = wf.artifact_digest(record)
    if states[index]["state"] in ("complete", "approved", "needs_review"):
        current = states[index]["record"]
        if current is not None and current["sha256"] == record["sha256"]:
            if idempotency_key:
                stages = copy.deepcopy(row.stages)
                replays = stages[body.stage][-1].setdefault("replays", {})
                if len(replays) >= wf.MAX_REVISIONS_PER_STAGE:
                    raise HTTPException(status.HTTP_409_CONFLICT, "this stage has reached its retry limit")
                replays[idempotency_key] = request_hash
                row.stages, row.updated_at = stages, utcnow()
                db.commit()
            return _out(row, project, db)
    record.update(
        {
            "created_at": utcnow().isoformat(),
            "approved_sha256": None,
            "idempotency_key": idempotency_key,
            "request_hash": request_hash,
        }
    )
    stages = copy.deepcopy(row.stages)
    history = stages.setdefault(body.stage, [])
    if len(history) >= wf.MAX_REVISIONS_PER_STAGE:
        raise HTTPException(status.HTTP_409_CONFLICT, "this stage has reached its revision limit")
    history.append(record)
    for preview in previews:
        existing = db.execute(
            select(StudioEditingPreview).where(
                StudioEditingPreview.workflow_id == row.id,
                StudioEditingPreview.stage_hash == record["sha256"],
                StudioEditingPreview.name == preview["name"],
            )
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                StudioEditingPreview(
                    workflow_id=row.id,
                    tenant_id=tenant_id,
                    stage_hash=record["sha256"],
                    name=preview["name"],
                    sha256=preview["sha256"],
                    content=preview["content"],
                )
            )
        elif (
            existing.tenant_id != tenant_id
            or existing.sha256 != preview["sha256"]
            or existing.content != preview["content"]
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, "the saved preview does not match the stage")
    row.stages, row.revision, row.updated_at = stages, row.revision + 1, utcnow()
    db.commit()
    audit("studio.editing_stage", project_id=str(project_id), stage=body.stage, artifact_sha256=record["sha256"])
    return _out(row, project, db)


def queue_stage(
    project_id: uuid.UUID,
    body: wf.StageInput,
    tenant_id: uuid.UUID,
    db: Session,
    idempotency_key: str | None = None,
) -> JobOut:
    project = owned_project(db, tenant_id, project_id, lock=True)
    options = {"project_id": str(project_id), "stage": body.model_dump(mode="json")}
    if idempotency_key:
        existing = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == idempotency_key))
        if existing is not None:
            return queue(db, tenant_id, "studio_editing_stage", project.name, options, idempotency_key)
    row = _workflow(db, tenant_id, project_id, lock=True)
    if body.expected_revision != row.revision:
        raise HTTPException(status.HTTP_409_CONFLICT, "workflow revision changed")
    states = _states(row, project, db)
    index = wf.STAGES.index(body.stage)
    if any(s["state"] not in ("complete", "approved") for s in states[:index]):
        raise HTTPException(status.HTTP_409_CONFLICT, "complete and approve the preceding stages first")
    return queue(db, tenant_id, "studio_editing_stage", project.name, options, idempotency_key)


@router.post(
    "/v1/studio/projects/{project_id}/editing-workflow/stages",
    response_model=JobOut,
    status_code=status.HTTP_202_ACCEPTED,
)
def save_stage(
    project_id: uuid.UUID,
    body: wf.StageInput,
    tenant_id: TenantId,
    db: DbSession,
    idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
) -> JobOut:
    """Queue a stage so hashing, preview extraction and measurements run in the job worker."""
    return queue_stage(project_id, body, tenant_id, db, idempotency_key)


@router.post("/v1/studio/projects/{project_id}/editing-workflow/stages/{stage}/approve", response_model=WorkflowOut)
def approve_stage(
    project_id: uuid.UUID, stage: Literal["look", "motion", "qa"], body: wf.Approval, tenant_id: TenantId, db: DbSession
) -> WorkflowOut:
    """A signed-in user reviews the exact artifact; the agent tool always requires a fresh user answer."""
    project = owned_project(db, tenant_id, project_id, lock=True)
    row = _workflow(db, tenant_id, project_id, lock=True)
    if body.expected_revision != row.revision:
        raise HTTPException(status.HTTP_409_CONFLICT, "workflow revision changed")
    state = _states(row, project, db, lock_media=True)[wf.STAGES.index(stage)]
    record = state["record"]
    if state["state"] != "needs_review" or record is None or record["sha256"] != body.artifact_sha256:
        raise HTTPException(status.HTTP_409_CONFLICT, "the stage changed or is not ready for review")
    original = record["artifact"]["evidence"]
    reviewed_project = _media_project(db, tenant_id, project, original, verify_file=True, lock=True)
    current, _ = _render_evidence(db, tenant_id, reviewed_project, uuid.UUID(original["job_id"]))
    if original.get("cleanup_job_id") and current["cleanup_source_sha256"] != original["cleanup_sha256"]:
        raise HTTPException(status.HTTP_409_CONFLICT, "the reviewed audio source changed")
    if current["sha256"] != original["sha256"]:
        raise HTTPException(status.HTTP_409_CONFLICT, "the reviewed video changed")
    for item in record["artifact"]["previews"]:
        preview = db.execute(
            select(StudioEditingPreview).where(
                StudioEditingPreview.workflow_id == row.id,
                StudioEditingPreview.tenant_id == tenant_id,
                StudioEditingPreview.stage_hash == record["sha256"],
                StudioEditingPreview.name == item["name"],
            )
        ).scalar_one_or_none()
        if (
            preview is None
            or preview.sha256 != item["sha256"]
            or hashlib.sha256(preview.content).hexdigest() != item["sha256"]
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, "the reviewed preview changed")
    if stage == "qa":
        if not body.visual_reviewed or not body.audio_listened:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "confirm visual and audio review first")
        if record["artifact"]["evidence"]["measurements"]["problems"]:
            raise HTTPException(status.HTTP_409_CONFLICT, "fix the measured QA problems before approval")
    stages = copy.deepcopy(row.stages)
    saved = stages[stage][-1]
    saved["approved_sha256"], saved["approved_at"] = body.artifact_sha256, utcnow().isoformat()
    if stage == "qa":
        saved["human_review"] = {
            "visual_reviewed": body.visual_reviewed,
            "audio_listened": body.audio_listened,
            "lip_sync_reviewed": body.lip_sync_reviewed,
        }
    row.stages, row.revision, row.updated_at = stages, row.revision + 1, utcnow()
    db.commit()
    audit("studio.editing_review", project_id=str(project_id), stage=stage, artifact_sha256=body.artifact_sha256)
    return _out(row, project, db)


@router.get("/v1/studio/projects/{project_id}/editing-workflow/previews/{stage_hash}/{name}")
def get_preview(project_id: uuid.UUID, stage_hash: str, name: str, tenant_id: TenantId, db: DbSession) -> Response:
    owned_project(db, tenant_id, project_id)
    row = _workflow(db, tenant_id, project_id)
    preview = db.execute(
        select(StudioEditingPreview).where(
            StudioEditingPreview.workflow_id == row.id,
            StudioEditingPreview.tenant_id == tenant_id,
            StudioEditingPreview.stage_hash == stage_hash,
            StudioEditingPreview.name == name,
        )
    ).scalar_one_or_none()
    if preview is None or hashlib.sha256(preview.content).hexdigest() != preview.sha256:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "preview not found")
    return Response(preview.content, media_type="image/png", headers={"Cache-Control": "private, no-store"})
