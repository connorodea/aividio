"""Save named script cuts over already retained project sources."""

import hashlib
import json
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select

from video_studio.db import Job, JobStatus, StudioNamedComposition, StudioProject, Upload, UploadStatus, utcnow
from video_studio.descript_callbacks import attach_callback, check_callback_replay
from video_studio.descript_projects import composition_name
from video_studio.studio.existing_sources import ready_project
from video_studio.studio.import_reservation import RESERVATION
from video_studio.studio.import_source import public_text
from video_studio.studio.project_media import project_uploads, source_file
from video_studio.studio.source_composition import (
    FPS,
    MAX_FRAMES,
    CompositionClip,
    CompositionPlan,
    composition_frame_at,
)
from video_studio.usage import admit


def _transcript(db, project, asset, name):
    if asset.has_audio is False:
        return {"words": []}
    if asset.id == project.upload_id:
        return project.transcript
    return db.scalar(
        select(Job.result["source_transcripts"][name])
        .where(
            Job.tenant_id == project.tenant_id,
            Job.kind == "studio_import",
            Job.status == JobStatus.SUCCEEDED,
            Job.purged_at.is_(None),
            Job.options[RESERVATION].as_string() == str(project.id),
            Job.result["project_id"].as_string() == str(project.id),
            Job.result["source_asset_ids"][name].as_string() == str(asset.id),
        )
        .order_by(Job.finished_at.desc(), Job.id)
        .limit(1)
    )


def _snapshot(comp, assets, transcripts):
    elapsed = 0
    words, labels, clips = [], [], []
    speaker_ids = {}
    all_labeled = True
    silent = any(clip.mute for clip in comp.clips)
    for clip in comp.clips:
        asset = assets[clip.media]
        start = round(composition_frame_at(elapsed) * 1000 / FPS)
        elapsed += asset.duration_ms
        frames = composition_frame_at(elapsed)
        end = round(frames * 1000 / FPS)
        if end <= start or frames > MAX_FRAMES:
            raise HTTPException(400, "Composition duration exceeds the supported frame range.")
        clips.append(CompositionClip(asset_id=asset.id, mute=clip.mute))
        if silent:
            continue
        data = transcripts[clip.media]
        if data is None:
            raise HTTPException(
                409, "A selected video has no retained transcript. Choose a transcribed video or mute the composition."
            )
        for index, (text, left, right) in enumerate(data["words"]):
            left, right = max(start, start + left), min(end, start + right)
            if right <= left:
                continue
            words.append([text, left, right])
            if data.get("speaker_labels") is None:
                all_labeled = False
            else:
                speaker = (asset.id, data["speaker_labels"][index])
                labels.append(speaker_ids.setdefault(speaker, len(speaker_ids)))
    graph = CompositionPlan(width=comp.width, height=comp.height, clips=tuple(clips))
    transcript = {"words": words, **({"speaker_labels": labels} if all_labeled and words else {})}
    return graph.model_dump(mode="json"), end, transcript


def save_named(db, tenant_id, body, key):
    if body.add_media:
        raise HTTPException(400, "Import new sources before creating named compositions.")
    digest = hashlib.sha256(
        json.dumps(body.model_dump(mode="json", exclude={"callback_url"}), sort_keys=True).encode()
    ).hexdigest()
    now = utcnow()
    decision = admit(db, tenant_id, now)
    project = ready_project(db, tenant_id, body.project_id, lock=True)
    if key is not None:
        old = db.scalar(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == key))
        if old is not None:
            if (old.options or {}).get("_named_digest") != digest:
                raise HTTPException(409, "Idempotency key reused with a different request.")
            check_callback_replay(db, old.id, tenant_id, body.callback_url)
            return old
    if not decision.allowed:
        raise HTTPException(429, decision.reason, headers={"Retry-After": str(decision.retry_after_s or 60)})
    names = [comp.name for comp in body.add_compositions]
    if any(
        not name or name != name.strip() or not name.isprintable() or public_text(name, "") != name for name in names
    ):
        raise HTTPException(400, "Provide a plain name for each composition.")
    if (
        (composition_name(db, project) or project.name) in names
        or len(set(names)) != len(names)
        or db.scalar(
            select(StudioNamedComposition.id)
            .where(StudioNamedComposition.project_id == project.id, StudioNamedComposition.name.in_(names))
            .limit(1)
        )
    ):
        raise HTTPException(409, "Composition names must be distinct within this project.")
    saved = db.scalar(
        select(func.count()).select_from(StudioNamedComposition).where(StudioNamedComposition.project_id == project.id)
    )
    if saved + len(names) > 100:
        raise HTTPException(409, "A project supports up to 100 saved named compositions.")
    files = {
        source.name: source
        for row in db.execute(project_uploads(tenant_id).where(StudioProject.id == project.id))
        if (source := source_file(row)).type == "video"
    }
    assets, transcripts = {}, {}
    for comp in body.add_compositions:
        if comp.fps is not None and comp.fps != FPS:
            raise HTTPException(400, "Named compositions support 30 fps.")
        for clip in comp.clips:
            if clip.media in assets:
                continue
            if clip.media not in files:
                raise HTTPException(400, "Each clip must name a retained video in this project.")
            asset = db.scalar(
                select(Upload)
                .where(
                    Upload.id == files[clip.media].asset_id,
                    Upload.tenant_id == tenant_id,
                    Upload.status == UploadStatus.READY,
                    Upload.deleted_at.is_(None),
                )
                .with_for_update()
            )
            if asset is None or not asset.duration_ms:
                raise HTTPException(400, "A retained video has no verified duration.")
            assets[clip.media] = asset
            transcripts[clip.media] = _transcript(db, project, asset, clip.media)
    created = []
    for comp in body.add_compositions:
        graph, duration, transcript = _snapshot(comp, assets, transcripts)
        ident = uuid4()
        db.add(
            StudioNamedComposition(
                id=ident,
                project_id=project.id,
                name=comp.name,
                graph=graph,
                duration_ms=duration,
                transcript=transcript,
            )
        )
        created.append({"id": str(ident), "name": comp.name})
    job = Job(
        tenant_id=tenant_id,
        kind="studio_import",
        topic="Named project compositions",
        idempotency_key=key,
        status=JobStatus.SUCCEEDED,
        progress=1,
        finished_at=now,
        options={RESERVATION: str(project.id), "_named_digest": digest},
        result={"project_id": str(project.id), "media_ms": 0, "created_compositions": created},
    )
    project.updated_at = now
    db.add(job)
    db.flush()
    attach_callback(db, job, body.callback_url)
    db.commit()
    return job
