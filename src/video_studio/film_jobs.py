"""Async job runners for the film workflow, style comparisons, and commissioning-backed shot frame gates.

All state is DB-backed (`Film`, `Commission`, `CommissionRevision`, `CommissionDecision`, `Job`).
All media artifacts stay in their producing job directory (`storage.job_dir`) and are rendered through
`video_studio.graphics.render.render_scene` via `video_studio.film_scene_spec`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import uuid
from pathlib import Path
from typing import Any

from video_studio import film as film_mod
from video_studio import film_llm, film_scene_spec, style_bible
from video_studio.db import Film, session_scope, utcnow
from video_studio.film import (
    FilmScene,
    FilmThumbnailConcept,
    build_film_timeline,
    default_test_scenes,
    enforce_text_rules,
    film_spec_digest,
    parse_film_scenes,
)
from video_studio.film_styles import DEFAULT_STYLE_TEST_STYLES, normalize_style_id
from video_studio.render import RenderError
from video_studio.storage import job_dir
from video_studio.studio import usage as meter


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    return path


def _load_owned_film(db, ctx) -> Film:
    fid = ctx.options.get("film_id")
    if not fid:
        raise RenderError("missing film_id in job options")
    row = film_mod.get_film_row(db, ctx.job.tenant_id, uuid.UUID(str(fid)))
    if row is None:
        raise RenderError(f"film {fid} not found")
    return row


def _existing_film_preview(ctx, row: Film) -> Path | None:
    """Return an existing rendered preview PNG from the film's latest render job dir if present."""
    if row.latest_render_job_id is not None:
        candidate = job_dir(ctx.settings.data_dir, ctx.job.tenant_id, row.latest_render_job_id) / "preview.png"
        if candidate.is_file():
            return candidate
    latest_render = (row.artifacts or {}).get("latest_render") or {}
    if latest_render.get("job_id") and latest_render.get("preview_file"):
        candidate = job_dir(ctx.settings.data_dir, ctx.job.tenant_id, uuid.UUID(str(latest_render["job_id"]))) / str(
            latest_render["preview_file"]
        )
        if candidate.is_file():
            return candidate
    return None


def _prepare_shot_gate_frame(
    db,
    ctx,
    *,
    shot_id: str,
    spec_sha: str,
    scenes: list[FilmScene],
    style_id: str,
    bible_dict: dict[str, Any],
    scene_index: int = 0,
    film_row: Film | None = None,
    existing_preview: Path | None = None,
) -> tuple[dict[str, Any], bool]:
    """Reuse or render a full-res reference frame PNG into `ctx.dir/reference_frame.png` and create/reuse
    its commissioning gate (`Commission` + `CommissionRevision`)."""
    cfg = style_bible.parse_style_bible(bible_dict)
    expected_size = (cfg.width, cfg.height)
    film_id_str = str(film_row.id) if film_row is not None else None

    existing = film_mod.find_matching_shot_gate(
        db,
        ctx.settings.data_dir,
        ctx.job.tenant_id,
        shot_id=shot_id,
        spec_sha256=spec_sha,
        film_id=film_id_str,
    )
    if existing is not None:
        comm, rev = existing
        fpath = film_mod.shot_gate_frame_path(ctx.settings.data_dir, ctx.job.tenant_id, rev.payload or {})
        if fpath is not None and film_mod._valid_png_dimensions(fpath, expected_size) is not None:
            dest = ctx.dir / "reference_frame.png"
            if fpath.resolve() != dest.resolve():
                shutil.copy2(fpath, dest)
            summary = film_mod.shot_gate_summary(db, comm, rev)
            return summary, bool(summary.get("reused_preview", False))

    dest = ctx.dir / "reference_frame.png"
    reused = False
    if existing_preview is not None and film_mod._valid_png_dimensions(existing_preview, expected_size) is not None:
        shutil.copy2(existing_preview, dest)
        reused = True
    else:
        film_scene_spec.render_reference_frame(
            scenes,
            style_id=style_id,
            style_bible_in=bible_dict,
            out_png=dest,
            scene_index=scene_index,
        )

    comm, rev = film_mod.create_shot_gate_commission(
        db,
        ctx.job.tenant_id,
        shot_id=shot_id,
        spec_sha256=spec_sha,
        preview_job_id=ctx.job.id,
        frame_path=dest,
        reused_preview=reused,
        film_id=film_id_str,
        channel_profile_id=film_row.channel_profile_id if film_row is not None else None,
        style_id=style_id,
        scene=scenes[min(scene_index, len(scenes) - 1)].model_dump(mode="json") if scenes else None,
    )
    if film_row is not None:
        film_row.shot_commission_id = comm.id
        film_row.updated_at = utcnow()
        db.commit()
    return film_mod.shot_gate_summary(db, comm, rev), reused


def run_film_ideas(ctx) -> dict[str, Any]:
    ctx.stage("ideas", 0.15, "generating film ideas")
    image_bytes: bytes | None = None
    ref_b64 = ctx.options.get("reference_image_b64")
    if ref_b64:
        image_bytes = base64.b64decode(ref_b64)
    count = int(ctx.options.get("count", 10))
    ideas = film_llm.generate_film_ideas(
        ctx.settings,
        reference_image=image_bytes,
        topic_hint=str(ctx.options.get("topic_hint", "")),
        style_bible_in=ctx.options.get("style_bible"),
        count=count,
    )
    rows = [i.model_dump(mode="json") for i in ideas]
    _write_json(ctx.dir / "ideas.json", {"ideas": rows, "reference_used": image_bytes is not None})
    return {
        "ideas": rows,
        "count": len(rows),
        "reference_used": image_bytes is not None,
        "fact_check_flagged": sum(1 for i in ideas if i.fact_check_required),
        "usage": [],
    }


def run_film_plan(ctx) -> dict[str, Any]:
    mode = ctx.options.get("mode", "plan")
    ctx.stage("plan", 0.2, "revising scene list" if mode == "revise" else "planning scene list")

    with session_scope() as db:
        row = _load_owned_film(db, ctx)
        explicit_scenes = ctx.options.get("scenes")
        notes = str(ctx.options.get("notes") or "")
        if explicit_scenes is not None:
            parsed = [FilmScene.model_validate(s) for s in explicit_scenes]
            scenes = enforce_text_rules(parsed, row.style_bible)
            new_title = str(ctx.options.get("title") or row.title)
        elif mode == "revise":
            revised = film_llm.revise_film_scenes(ctx.settings, film=row, notes=notes)
            scenes = revised.scenes
            new_title = revised.title
        else:
            planned = film_llm.plan_film_scenes(
                ctx.settings,
                idea=row.idea,
                title=ctx.options.get("title"),
                style_bible_in={"name": row.title, "config": row.style_bible},
                duration_s=ctx.options.get("duration_s"),
            )
            scenes = planned.scenes
            new_title = planned.title

        row.title = new_title[:200]
        row.latest_plan_job_id = ctx.job.id
        film_mod.record_film_plan_revision(db, row, scenes, notes=notes or "initial scene plan")
        db.commit()
        payload = film_mod.serialize_film(db, row)

    _write_json(ctx.dir / "film.json", payload)
    _write_json(ctx.dir / "scenes.json", payload["scenes"])
    if payload.get("timeline"):
        _write_json(ctx.dir / "timeline.json", payload["timeline"])
    return {
        "film_id": payload["id"],
        "commission_id": payload["commission_id"],
        "title": payload["title"],
        "status": payload["status"],
        "revision": payload["revision"],
        "scene_count": len(payload["scenes"]),
        "duration_s": payload["total_duration_s"],
        "scenes": payload["scenes"],
        "usage": [],
    }


def run_film_render(ctx) -> dict[str, Any]:
    skip_gate = bool(ctx.options.get("skip_frame_gate", False))
    shot_id = str(ctx.options.get("shot_id") or "film_main")

    with session_scope() as db:
        row = _load_owned_film(db, ctx)
        if row.status == "awaiting_approval":
            raise RenderError("film plan is awaiting_approval; approve it before rendering")
        scenes = parse_film_scenes(row.scene_plan or [])
        if not scenes:
            raise RenderError("film has no scenes to render")
        spec_sha = film_spec_digest(row.style_id, row.style_bible or {}, scenes)

        if not skip_gate:
            existing = film_mod.find_matching_shot_gate(
                db,
                ctx.settings.data_dir,
                ctx.job.tenant_id,
                shot_id=shot_id,
                spec_sha256=spec_sha,
                film_id=str(row.id),
            )
            if existing is None or existing[0].status != "approved":
                ctx.stage("frame_gate", 0.25, "rendering reference test frame")
                gate_summary, reused = _prepare_shot_gate_frame(
                    db,
                    ctx,
                    shot_id=shot_id,
                    spec_sha=spec_sha,
                    scenes=scenes,
                    style_id=row.style_id,
                    bible_dict=row.style_bible or {},
                    film_row=row,
                    existing_preview=_existing_film_preview(ctx, row),
                )
                payload = film_mod.serialize_film(db, row)
                _write_json(ctx.dir / "film.json", payload)
                return {
                    "film_id": payload["id"],
                    "status": payload["status"],
                    "gate_status": "awaiting_frame_approval",
                    "frame_gate": gate_summary,
                    "reused_preview": reused,
                    "usage": [],
                }

        row.status = "rendering"
        row.updated_at = utcnow()
        film_title = row.title
        film_style_id = row.style_id
        film_bible = dict(row.style_bible or {})
        db.commit()

    ctx.stage("render", 0.1, "rendering animated film via graphics.render")
    out_mp4 = ctx.dir / "output.mp4"
    info = film_scene_spec.render_film(
        scenes,
        style_id=film_style_id,
        style_bible_in=film_bible,
        out_mp4=out_mp4,
        work_dir=ctx.dir / "work",
        title=film_title,
        on_progress=lambda frac, detail: ctx.on_progress(0.1 + 0.85 * frac, detail),
    )

    tl = build_film_timeline(
        scenes,
        film_bible,
        video_asset_path="output.mp4",
        video_sha256=info["output_sha256"],
        audio_asset_path="work/soundtrack.wav",
        audio_sha256=info["sfx_sha256"],
    ).model_dump(mode="json")

    with session_scope() as db:
        row = _load_owned_film(db, ctx)
        row.status = "rendered"
        row.latest_render_job_id = ctx.job.id
        row.timeline = tl
        artifacts = dict(row.artifacts or {})
        artifacts["latest_render"] = {
            "job_id": str(ctx.job.id),
            "file": "output.mp4",
            "preview_file": "preview.png",
            "sha256": info["output_sha256"],
            "width": info["width"],
            "height": info["height"],
            "fps": info["fps"],
            "size_bytes": info["size_bytes"],
        }
        row.artifacts = artifacts
        row.updated_at = utcnow()
        db.commit()
        payload = film_mod.serialize_film(db, row)

    _write_json(ctx.dir / "film.json", payload)
    _write_json(ctx.dir / "scenes.json", payload["scenes"])
    _write_json(ctx.dir / "timeline.json", tl)
    return {
        "film_id": payload["id"],
        "status": payload["status"],
        "revision": payload["revision"],
        "gate_status": "skipped" if skip_gate else "approved",
        **info,
        "usage": [meter.charge("renders", 1.0)],
    }


def run_film_fix(ctx) -> dict[str, Any]:
    notes = str(ctx.options.get("notes") or "")
    auto_render = bool(ctx.options.get("auto_render", True))
    ctx.stage("fix", 0.15, "applying director fix notes")

    with session_scope() as db:
        row = _load_owned_film(db, ctx)
        revised = film_llm.revise_film_scenes(ctx.settings, film=row, notes=notes)
        row.title = revised.title[:200]
        film_mod.record_film_plan_revision(db, row, revised.scenes, notes=notes, auto_approve=True)
        film_title = row.title
        film_style_id = row.style_id
        film_bible = dict(row.style_bible or {})
        scenes = revised.scenes
        db.commit()
        if not auto_render:
            payload = film_mod.serialize_film(db, row)
            _write_json(ctx.dir / "film.json", payload)
            _write_json(ctx.dir / "scenes.json", payload["scenes"])
            if payload.get("timeline"):
                _write_json(ctx.dir / "timeline.json", payload["timeline"])
            return {
                "film_id": payload["id"],
                "status": payload["status"],
                "revision": payload["revision"],
                "scene_count": len(scenes),
                "usage": [],
            }

    ctx.stage("render", 0.35, "re-rendering after fix via graphics.render")
    out_mp4 = ctx.dir / "output.mp4"
    info = film_scene_spec.render_film(
        scenes,
        style_id=film_style_id,
        style_bible_in=film_bible,
        out_mp4=out_mp4,
        work_dir=ctx.dir / "work",
        title=film_title,
        on_progress=lambda frac, detail: ctx.on_progress(0.35 + 0.6 * frac, detail),
    )
    tl = build_film_timeline(
        scenes,
        film_bible,
        video_asset_path="output.mp4",
        video_sha256=info["output_sha256"],
        audio_asset_path="work/soundtrack.wav",
        audio_sha256=info["sfx_sha256"],
    ).model_dump(mode="json")

    with session_scope() as db:
        row = _load_owned_film(db, ctx)
        row.status = "rendered"
        row.latest_render_job_id = ctx.job.id
        row.timeline = tl
        artifacts = dict(row.artifacts or {})
        artifacts["latest_render"] = {
            "job_id": str(ctx.job.id),
            "file": "output.mp4",
            "preview_file": "preview.png",
            "sha256": info["output_sha256"],
            "width": info["width"],
            "height": info["height"],
            "fps": info["fps"],
            "size_bytes": info["size_bytes"],
        }
        row.artifacts = artifacts
        row.updated_at = utcnow()
        db.commit()
        payload = film_mod.serialize_film(db, row)

    _write_json(ctx.dir / "film.json", payload)
    _write_json(ctx.dir / "scenes.json", payload["scenes"])
    _write_json(ctx.dir / "timeline.json", tl)
    return {
        "film_id": payload["id"],
        "status": payload["status"],
        "revision": payload["revision"],
        "notes": notes,
        **info,
        "usage": [meter.charge("renders", 1.0)],
    }


def run_film_export(ctx) -> dict[str, Any]:
    with session_scope() as db:
        row = _load_owned_film(db, ctx)
        if row.status == "awaiting_approval":
            raise RenderError("film must be approved before exporting")
        scenes = parse_film_scenes(row.scene_plan or [])
        if not scenes:
            raise RenderError("film has no scenes to export")
        film_title = row.title
        film_style_id = row.style_id
        film_bible = dict(row.style_bible or {})
        film_status = row.status
        latest_render_job = row.latest_render_job_id
        total_s = round(sum(s.duration_s for s in scenes), 2)

    ctx.stage("export", 0.2, "exporting master film")
    out_mp4 = ctx.dir / "output.mp4"
    latest_mp4 = (
        job_dir(ctx.settings.data_dir, ctx.job.tenant_id, latest_render_job) / "output.mp4"
        if latest_render_job is not None
        else None
    )

    if latest_mp4 is not None and latest_mp4.is_file() and film_status in ("rendered", "exported"):
        ctx.dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(latest_mp4, out_mp4)
        cfg = style_bible.parse_style_bible(film_bible)
        info: dict[str, Any] = {
            "output": str(out_mp4),
            "output_sha256": hashlib.sha256(out_mp4.read_bytes()).hexdigest(),
            "width": cfg.width,
            "height": cfg.height,
            "fps": cfg.fps,
            "duration_ms": int(round(total_s * 1000)),
            "size_bytes": out_mp4.stat().st_size,
            "reused_render": True,
            "source_job_id": str(latest_render_job),
        }
    else:
        info = film_scene_spec.render_film(
            scenes,
            style_id=film_style_id,
            style_bible_in=film_bible,
            out_mp4=out_mp4,
            work_dir=ctx.dir / "work",
            title=film_title,
            on_progress=lambda frac, detail: ctx.on_progress(0.2 + 0.75 * frac, detail),
        )
        info["reused_render"] = False

    with session_scope() as db:
        row = _load_owned_film(db, ctx)
        row.status = "exported"
        row.latest_export_job_id = ctx.job.id
        artifacts = dict(row.artifacts or {})
        artifacts["latest_export"] = {
            "job_id": str(ctx.job.id),
            "file": "output.mp4",
            "sha256": info["output_sha256"],
            "quality": ctx.options.get("quality", "high"),
            "size_bytes": info["size_bytes"],
        }
        row.artifacts = artifacts
        row.updated_at = utcnow()
        db.commit()
        payload = film_mod.serialize_film(db, row)

    manifest = {
        "film_id": payload["id"],
        "title": payload["title"],
        "revision": payload["revision"],
        "style_id": payload["style_id"],
        "format": "mp4",
        "quality": ctx.options.get("quality", "high"),
        **info,
    }
    _write_json(ctx.dir / "export.json", manifest)
    _write_json(ctx.dir / "film.json", payload)
    _write_json(ctx.dir / "scenes.json", payload["scenes"])
    if payload.get("timeline"):
        _write_json(ctx.dir / "timeline.json", payload["timeline"])
    return {**manifest, "status": payload["status"], "usage": [meter.charge("renders", 1.0)]}


def run_film_thumbnails(ctx) -> dict[str, Any]:
    ctx.stage("thumbnails", 0.2, "designing 3 thumbnails (1280x720, <= 3 words)")
    with session_scope() as db:
        row = _load_owned_film(db, ctx)
        explicit = ctx.options.get("concepts")
        if explicit:
            concepts = [FilmThumbnailConcept.model_validate(c) for c in explicit][:3]
        elif ctx.options.get("offline"):
            concepts = film_llm.fallback_thumbnail_concepts(row)
        else:
            concepts = film_llm.generate_thumbnail_concepts(ctx.settings, film=row)
        film_title = row.title
        film_style_id = row.style_id
        film_bible = dict(row.style_bible or {})

    ctx.stage("thumbnails", 0.55, "rendering 1280x720 thumbnail PNGs via graphics.render")
    thumbs = film_scene_spec.render_thumbnails(film_title, film_style_id, film_bible, concepts, ctx.dir)
    stored_thumbs = [{**item, "job_id": str(ctx.job.id)} for item in thumbs]

    with session_scope() as db:
        row = _load_owned_film(db, ctx)
        row.latest_thumbnails_job_id = ctx.job.id
        artifacts = dict(row.artifacts or {})
        artifacts["thumbnails"] = stored_thumbs
        row.artifacts = artifacts
        row.updated_at = utcnow()
        db.commit()
        payload = film_mod.serialize_film(db, row)

    _write_json(ctx.dir / "film.json", payload)
    return {
        "film_id": payload["id"],
        "count": len(stored_thumbs),
        "thumbnails": stored_thumbs,
        "usage": [meter.charge("images", float(len(stored_thumbs)))],
    }


def run_film_titles(ctx) -> dict[str, Any]:
    ctx.stage("titles", 0.3, "generating 5 title options")
    with session_scope() as db:
        row = _load_owned_film(db, ctx)
        titles = film_llm.generate_film_titles(ctx.settings, film=row)
        row.titles = titles
        row.latest_titles_job_id = ctx.job.id
        row.updated_at = utcnow()
        db.commit()
        film_id = str(row.id)

    _write_json(ctx.dir / "titles.json", {"film_id": film_id, "titles": titles})
    return {
        "film_id": film_id,
        "count": len(titles),
        "titles": titles,
        "usage": [],
    }


def run_film_style_test(ctx) -> dict[str, Any]:
    raw_styles = ctx.options.get("styles") or list(DEFAULT_STYLE_TEST_STYLES)
    style_ids = [normalize_style_id(str(s)) for s in raw_styles]
    duration_s = float(ctx.options.get("duration_s", 10.0))
    title = str(ctx.options.get("title") or "STYLE TEST")
    ctx.stage("style_test", 0.05, f"rendering {len(style_ids)} styles side by side via graphics.render")
    info = film_scene_spec.render_style_comparison(
        style_ids,
        duration_s=duration_s,
        out_mp4=ctx.dir / "output.mp4",
        work_dir=ctx.dir / "work",
        style_bible_in=ctx.options.get("style_bible"),
        title=title,
        on_progress=lambda frac, detail: ctx.on_progress(0.05 + 0.9 * frac, detail),
    )
    return {**info, "usage": [meter.charge("renders", 1.0)]}


def run_film_shot_preview(ctx) -> dict[str, Any]:
    ctx.stage("shot_preview", 0.2, "rendering full-res reference test frame via graphics.render")
    shot_id = str(ctx.options.get("shot_id") or "shot_1")
    film_id = ctx.options.get("film_id")
    style_id = normalize_style_id(str(ctx.options.get("style_id") or "flat_design"))
    bible_dict = ctx.options.get("style_bible") or style_bible.parse_style_bible(None).model_dump(mode="json")
    scene_index = int(ctx.options.get("scene_index", 0))

    with session_scope() as db:
        film_row: Film | None = None
        existing_preview: Path | None = None
        if film_id:
            film_row = film_mod.get_film_row(db, ctx.job.tenant_id, uuid.UUID(str(film_id)))
            if film_row is None:
                raise RenderError(f"film {film_id} not found")
            scenes = parse_film_scenes(film_row.scene_plan or [])
            style_id = film_row.style_id
            bible_dict = dict(film_row.style_bible or {})
            spec_sha = film_spec_digest(style_id, bible_dict, scenes)
            existing_preview = _existing_film_preview(ctx, film_row)
        else:
            raw_scene = ctx.options.get("scene")
            scenes = [FilmScene.model_validate(raw_scene)] if raw_scene else default_test_scenes(4.0)[:1]
            spec_sha = str(ctx.options.get("spec_sha256") or "")
            if not spec_sha:
                spec_sha = hashlib.sha256(
                    json.dumps(
                        {
                            "shot_id": shot_id,
                            "style_id": style_id,
                            "scenes": [s.model_dump(mode="json") for s in scenes],
                        },
                        sort_keys=True,
                    ).encode()
                ).hexdigest()

        preview_override = ctx.options.get("preview_path")
        if preview_override and Path(str(preview_override)).is_file():
            existing_preview = Path(str(preview_override))

        summary, reused = _prepare_shot_gate_frame(
            db,
            ctx,
            shot_id=shot_id,
            spec_sha=spec_sha,
            scenes=scenes,
            style_id=style_id,
            bible_dict=bible_dict,
            scene_index=scene_index,
            film_row=film_row,
            existing_preview=existing_preview,
        )

    return {
        "frame_gate": summary,
        "reused_preview": reused,
        "usage": [],
    }


def run_film_shot_render(ctx) -> dict[str, Any]:
    ctx.stage("shot_render", 0.15, "checking commissioning reference-frame decision")
    gate_id = ctx.options.get("gate_id")
    skip_gate = bool(ctx.options.get("skip_frame_gate", False))
    shot_id = str(ctx.options.get("shot_id") or "shot_1")
    film_id = ctx.options.get("film_id")
    style_id = normalize_style_id(str(ctx.options.get("style_id") or "flat_design"))
    bible_dict = ctx.options.get("style_bible") or style_bible.parse_style_bible(None).model_dump(mode="json")

    with session_scope() as db:
        if gate_id:
            loaded = film_mod.load_shot_gate(db, ctx.job.tenant_id, uuid.UUID(str(gate_id)))
            if loaded is None:
                raise RenderError("reference frame gate not found")
            comm, rev = loaded
            if not skip_gate and comm.status != "approved":
                raise RenderError(f"reference frame {comm.id} is {comm.status}; approve before full render")
            payload = rev.payload or {}
            shot_id = str(payload.get("shot_id") or shot_id)
            film_id = payload.get("film_id") or film_id
            if not ctx.options.get("style_id") and payload.get("style_id"):
                style_id = normalize_style_id(str(payload["style_id"]))

        if film_id:
            row = film_mod.get_film_row(db, ctx.job.tenant_id, uuid.UUID(str(film_id)))
            if row is None:
                raise RenderError(f"film {film_id} not found")
            scenes = parse_film_scenes(row.scene_plan or [])
            style_id = row.style_id
            bible_dict = dict(row.style_bible or {})
            spec_sha = film_spec_digest(style_id, bible_dict, scenes)
        else:
            raw_scene = ctx.options.get("scene")
            scenes = [FilmScene.model_validate(raw_scene)] if raw_scene else default_test_scenes(4.0)[:1]
            spec_sha = str(ctx.options.get("spec_sha256") or "")

        if not gate_id and not skip_gate:
            try:
                film_mod.require_approved_shot_gate(
                    db,
                    ctx.settings.data_dir,
                    ctx.job.tenant_id,
                    shot_id=shot_id,
                    spec_sha256=spec_sha,
                    film_id=str(film_id) if film_id else None,
                    skip_frame_gate=False,
                )
            except film_mod.FrameGateError as exc:
                raise RenderError(str(exc)) from exc

    ctx.stage("shot_render", 0.3, "rendering full shot via graphics.render")
    info = film_scene_spec.render_film(
        scenes,
        style_id=style_id,
        style_bible_in=bible_dict,
        out_mp4=ctx.dir / "output.mp4",
        work_dir=ctx.dir / "work",
        on_progress=lambda frac, detail: ctx.on_progress(0.3 + 0.65 * frac, detail),
    )
    return {
        "shot_id": shot_id,
        "film_id": film_id,
        "gate_id": gate_id,
        "gate_status": "skipped" if skip_gate else "approved",
        **info,
        "usage": [meter.charge("renders", 1.0)],
    }


FILM_RUNNERS = {
    "film_ideas": run_film_ideas,
    "film_plan": run_film_plan,
    "film_render": run_film_render,
    "film_fix": run_film_fix,
    "film_export": run_film_export,
    "film_thumbnails": run_film_thumbnails,
    "film_titles": run_film_titles,
    "film_style_test": run_film_style_test,
    "film_shot_preview": run_film_shot_preview,
    "film_shot_render": run_film_shot_render,
}
