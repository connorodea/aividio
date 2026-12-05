"""Private, source-authorized MP4 render of an immutable named cut."""

from uuid import UUID

from sqlalchemy import select

from video_studio.creator.media import sha256_file
from video_studio.db import (
    Job,
    JobStatus,
    StudioNamedComposition,
    StudioProject,
    StudioProjectSource,
    Upload,
    session_scope,
    utcnow,
)
from video_studio.graphics.audio_stage import AudioStageError
from video_studio.pipeline import Cancelled
from video_studio.render import RenderError
from video_studio.storage import job_dir
from video_studio.studio import usage as meter
from video_studio.studio.owned_composition import CompositionError, source_pins, stage_sources
from video_studio.studio.project_media import project_uploads
from video_studio.studio.source_composition import CompositionPlan, render_composition
from video_studio.usage import RESERVED_RENDER_MS, lock_tenant


def retained_pins(db, tenant_id, project_id, graph):
    wanted = {clip.asset_id for clip in graph.clips}
    # Lock retained memberships before checking the project inventory. The project row
    # lock held by callers also protects its original-upload fallback.
    db.execute(
        select(StudioProjectSource.upload_id)
        .where(StudioProjectSource.project_id == project_id, StudioProjectSource.upload_id.in_(wanted))
        .order_by(StudioProjectSource.upload_id)
        .with_for_update()
    ).all()
    rows = db.execute(project_uploads(tenant_id).where(StudioProject.id == project_id, Upload.id.in_(wanted)))
    if {row.asset_id for row in rows} != wanted:
        raise CompositionError("A selected source is no longer retained by this project.")
    return source_pins(db, tenant_id, wanted)


def render_named(ctx, project):
    if ctx.settings.storage_backend != "local":
        raise RenderError("Named composition renders require local media storage.")
    cut_id = UUID(ctx.options["named_composition_id"])
    graph = CompositionPlan.model_validate(ctx.options["_graph"])
    pins = ctx.options["_source_pins"]
    duration_ms = ctx.options[RESERVED_RENDER_MS]
    if ctx.max_output_ms and duration_ms > ctx.max_output_ms:
        raise RenderError("The named cut exceeds the workspace edit export limit.")

    def verify_inputs(db):
        # Project deletion takes this same lock before removing named cuts.
        current_project = db.scalar(
            select(StudioProject.id)
            .where(
                StudioProject.id == project.id,
                StudioProject.tenant_id == ctx.job.tenant_id,
                StudioProject.deleted_at.is_(None),
            )
            .with_for_update()
        )
        if current_project is None:
            raise RenderError("The source project was deleted before export.")
        cut = db.scalar(
            select(StudioNamedComposition)
            .where(StudioNamedComposition.id == cut_id, StudioNamedComposition.project_id == project.id)
            .with_for_update()
        )
        try:
            current_pins = retained_pins(db, ctx.job.tenant_id, project.id, graph)
        except CompositionError as exc:
            raise RenderError(str(exc)) from None
        if cut is None or cut.graph != ctx.options["_graph"] or cut.duration_ms != duration_ms or current_pins != pins:
            raise RenderError("The named composition or its sources changed before export.")

    ctx.stage("read", 0.02, "checking the selected sources")
    with session_scope() as db:
        verify_inputs(db)
    directory = ctx.dir
    try:
        sources = stage_sources(
            ctx.settings.data_dir,
            ctx.job.tenant_id,
            pins,
            directory,
            lambda: ctx.stage("read", 0.03, "checking the selected sources"),
        )
    except (AudioStageError, CompositionError):
        raise RenderError("A selected source no longer matches its admitted media.") from None
    output = directory / "output.mp4"
    summary = render_composition(
        graph,
        sources,
        output,
        timeout_s=ctx.timeout,
        progress=lambda f: ctx.stage("render", 0.05 + 0.90 * f, "rendering the named cut"),
    )
    if summary["duration_ms"] != duration_ms:
        raise RenderError("The rendered duration differs from the saved cut.")
    summary.update(
        {
            "kind": "studio_render",
            "project_id": str(project.id),
            "composition_id": str(cut_id),
            "file": "output.mp4",
            "sha256": sha256_file(output),
            "charged": [meter.charge("media_minutes", meter.minutes(duration_ms)), meter.charge("renders", 1)],
        }
    )
    with session_scope() as db:
        lock_tenant(db, ctx.job.tenant_id)
        active = db.scalar(
            select(Job).where(Job.id == ctx.job.id, Job.tenant_id == ctx.job.tenant_id).with_for_update()
        )
        if (
            active is None
            or active.status != JobStatus.RUNNING
            or active.attempts != ctx.job.attempts
            or active.cancel_requested
        ):
            raise Cancelled("named render stopped")
        verify_inputs(db)
        meter.record(db, ctx.job.tenant_id, summary["charged"], active.id, project.id)
        active.result, active.status, active.progress = summary, JobStatus.SUCCEEDED, 1
        active.finished_at, active.stage, active.detail, active.error = utcnow(), None, "done", None
        db.flush()
        output.replace(job_dir(ctx.settings.data_dir, ctx.job.tenant_id, active.id) / "output.mp4")
    return summary
