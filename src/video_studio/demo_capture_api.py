"""Authenticated HTTP API for Repeatable Playwright Demo Capture with Synthetic Data (VS-12-006).

Endpoints (all require tenant auth via `TenantId` and enforce strict 404 cross-tenant isolation):
  POST /v1/demo-captures/fixture                            Build a deterministic synthetic fixture
  POST /v1/demo-captures/script                             Generate a Playwright .mjs capture runner script
  POST /v1/demo-captures/plan-crop                          Compute control-tracked 1080x1920 crop windows
  POST /v1/demo-captures/runs                               Run a synthetic demo capture pipeline (201)
  GET  /v1/demo-captures/runs                               List demo capture runs for the authenticated tenant
  GET  /v1/demo-captures/runs/{run_id}                      Inspect one owned demo capture run
  GET  /v1/demo-captures/runs/{run_id}/timeline             Read canonical Timeline JSON with Asset Provenance
  GET  /v1/demo-captures/runs/{run_id}/verify               Read ffprobe/audio/caption/control verification report
  GET  /v1/demo-captures/runs/{run_id}/artifacts/{artifact} Download an owned run artifact (MP4, PNG, MJS, JSON, SRT)
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import uuid
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from video_studio import demo_capture as dc
from video_studio.api import DbSession, TenantId
from video_studio.compute_quota import (
    ComputeConcurrencyExceeded,
    acquire_cpu_slot,
    raise_cpu_concurrency_http_error,
)
from video_studio.config import Settings, get_settings
from video_studio.db import Tenant
from video_studio.observability import audit
from video_studio.spend import cpu_ops_limit

router = APIRouter(prefix="/v1/demo-captures")

_ARTIFACT_MEDIA_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".png": "image/png",
    ".json": "application/json",
    ".mjs": "text/javascript; charset=utf-8",
    ".srt": "application/x-subrip; charset=utf-8",
    ".wav": "audio/wav",
}


class _StrictIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FixtureIn(_StrictIn):
    seed: int = Field(default=42, ge=0, le=2**31 - 1)


class ScriptIn(_StrictIn):
    seed: int = Field(default=42, ge=0, le=2**31 - 1)
    step_duration_ms: int = Field(default=2000, ge=500, le=15_000)
    plan: dict[str, Any] | None = None


class PlanCropIn(_StrictIn):
    boxes: list[dict[str, Any]] = Field(min_length=1, max_length=24)
    src_width: int = Field(default=1920, ge=640, le=3840)
    src_height: int = Field(default=1080, ge=360, le=2160)
    dst_width: int = Field(default=1080, ge=360, le=2160)
    dst_height: int = Field(default=1920, ge=640, le=3840)
    safe_margin_px: int = Field(default=48, ge=0, le=240)


class DemoRunCreateIn(_StrictIn):
    seed: int = Field(default=42, ge=0, le=2**31 - 1)
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    step_duration_ms: int = Field(default=2000, ge=500, le=15_000)
    plan: dict[str, Any] | None = None
    render_landscape: bool = True
    safe_margin_px: int = Field(default=48, ge=0, le=240)


def _store(settings: Settings | None = None) -> dc.DemoCaptureStore:
    cfg = settings if settings is not None else get_settings()
    return dc.DemoCaptureStore(cfg.data_dir / "demo_captures")


def _tenant_cpu_limit(db: DbSession, tenant_id: uuid.UUID) -> int:
    settings = get_settings()
    plan_name = "free"
    tenant = db.get(Tenant, tenant_id)
    if tenant is not None and tenant.plan:
        plan_name = tenant.plan
    return cpu_ops_limit(settings, plan_name)


def _resolve_plan_and_fixture(
    *,
    seed: int,
    step_duration_ms: int,
    raw_plan: dict[str, Any] | None,
) -> tuple[dc.SyntheticDemoFixture, dc.DemoCapturePlan]:
    fixture = dc.build_synthetic_fixture(seed=seed)
    if raw_plan is None:
        plan = dc.default_studio_demo_plan(fixture, step_duration_ms=step_duration_ms)
    else:
        dc.validate_synthetic_value(raw_plan, field_path="plan")
        plan = dc.DemoCapturePlan.model_validate(raw_plan)
    return fixture, plan


def _list_top_level_artifacts(run_dir: Path) -> list[str]:
    if not run_dir.is_dir():
        return []
    names: list[str] = []
    for entry in sorted(run_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.name.startswith("."):
            continue
        names.append(entry.name)
    return names


def _sanitize_verify_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Strip server-local filesystem paths from verify.json before returning over HTTP."""
    out = dict(payload)
    for key in ("vertical", "landscape"):
        section = out.get(key)
        if not isinstance(section, dict):
            continue
        sec_copy = dict(section)
        checks = sec_copy.get("step_checks")
        if isinstance(checks, list):
            clean_checks = []
            for item in checks:
                if not isinstance(item, dict):
                    continue
                c = dict(item)
                raw_frame = c.get("sampled_frame")
                if isinstance(raw_frame, str) and raw_frame:
                    c["sampled_frame"] = Path(raw_frame).name
                clean_checks.append(c)
            sec_copy["step_checks"] = clean_checks
        out[key] = sec_copy
    return out


def _sanitize_error(err: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(err, dict):
        return None
    clean: dict[str, Any] = {}
    for key, val in err.items():
        if key == "diagnostic_frame_path":
            clean["diagnostic_artifact"] = Path(val).name if isinstance(val, str) and val else None
        elif key == "report_path":
            clean["report_artifact"] = Path(val).name if isinstance(val, str) and val else None
        elif isinstance(val, str):
            clean[key] = dc.scrub_demo_secrets(val)
        else:
            clean[key] = val
    return clean


def _sanitize_run(run_meta: dict[str, Any], *, include_verification: bool = False) -> dict[str, Any]:
    run_dir = Path(run_meta["run_dir"])
    artifacts = _list_top_level_artifacts(run_dir)
    out: dict[str, Any] = {
        "run_id": run_meta["run_id"],
        "tenant_id": run_meta["tenant_id"],
        "title": run_meta["title"],
        "seed": run_meta["seed"],
        "status": run_meta["status"],
        "artifacts": artifacts,
        "has_vertical_mp4": "demo_vertical_1080x1920.mp4" in artifacts,
        "has_landscape_mp4": "demo_landscape_1920x1080.mp4" in artifacts,
        "has_timeline": "timeline.json" in artifacts,
        "has_verify": "verify.json" in artifacts,
        "has_diagnostic_frame": "diagnostic_frame.png" in artifacts,
        "error": _sanitize_error(run_meta.get("error")),
        "created_at": run_meta["created_at"],
        "finished_at": run_meta["finished_at"],
    }
    if include_verification and "verify.json" in artifacts:
        verify_path = run_dir / "verify.json"
        if verify_path.is_file() and not verify_path.is_symlink():
            out["verification"] = _sanitize_verify_payload(json.loads(verify_path.read_text(encoding="utf-8")))
    return out


def _raise_for_demo_error(exc: dc.DemoCaptureError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.post("/fixture")
def build_fixture(body: FixtureIn, tenant_id: TenantId) -> dict[str, Any]:
    """Generate a deterministic synthetic fixture with safe synthetic domains and zero secrets."""
    _ = tenant_id
    try:
        fixture = dc.build_synthetic_fixture(seed=body.seed)
    except dc.DemoCaptureError as exc:
        _raise_for_demo_error(exc)
    return fixture.model_dump()


@router.post("/script")
def generate_script(body: ScriptIn, tenant_id: TenantId) -> dict[str, Any]:
    """Generate a repeatable Playwright .mjs capture runner script for a synthetic demo plan."""
    _ = tenant_id
    try:
        fixture, plan = _resolve_plan_and_fixture(
            seed=body.seed,
            step_duration_ms=body.step_duration_ms,
            raw_plan=body.plan,
        )
        script = dc.generate_playwright_mjs_script(plan, fixture)
    except dc.DemoCaptureError as exc:
        _raise_for_demo_error(exc)
    return {
        "plan": plan.model_dump(),
        "fixture": fixture.model_dump(),
        "script": script,
        "script_sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
    }


@router.post("/plan-crop")
def plan_vertical_crop(body: PlanCropIn, tenant_id: TenantId) -> dict[str, Any]:
    """Compute control-tracked vertical crop windows guaranteeing every key control remains in frame."""
    _ = tenant_id
    try:
        boxes = [dc.ControlBox.model_validate(item) for item in body.boxes]
        windows = dc.compute_vertical_control_crop(
            boxes,
            src_w=body.src_width,
            src_h=body.src_height,
            dst_w=body.dst_width,
            dst_h=body.dst_height,
            safe_margin_px=body.safe_margin_px,
        )
    except dc.DemoCaptureError as exc:
        _raise_for_demo_error(exc)
    return {
        "src_width": body.src_width,
        "src_height": body.src_height,
        "dst_width": body.dst_width,
        "dst_height": body.dst_height,
        "safe_margin_px": body.safe_margin_px,
        "all_controls_in_frame": all(w.control_in_frame_ratio == 1.0 for w in windows),
        "crop_windows": [w.to_dict() for w in windows],
    }


@router.post("/runs", status_code=status.HTTP_201_CREATED)
async def create_demo_run(
    body: DemoRunCreateIn,
    tenant_id: TenantId,
    db: DbSession,
) -> dict[str, Any]:
    """Execute a repeatable synthetic demo capture, build provenance-tracked timelines, and render MP4s."""
    try:
        fixture, plan = _resolve_plan_and_fixture(
            seed=body.seed,
            step_duration_ms=body.step_duration_ms,
            raw_plan=body.plan,
        )
    except dc.DemoCaptureError as exc:
        _raise_for_demo_error(exc)

    store = _store()
    tid = str(tenant_id)
    run_id = body.run_id or f"demo_{uuid.uuid4().hex[:16]}"
    limit = _tenant_cpu_limit(db, tenant_id)

    try:
        with acquire_cpu_slot(tenant_id, limit=limit, operation="demo_capture_run"):
            result = await run_in_threadpool(
                dc.run_demo_capture_pipeline,
                tid,
                plan,
                fixture,
                store=store,
                run_id=run_id,
                render_landscape=body.render_landscape,
                safe_margin_px=body.safe_margin_px,
            )
    except ComputeConcurrencyExceeded as exc:
        raise_cpu_concurrency_http_error(exc)
    except dc.DemoAssertionError as exc:
        audit(
            "demo_capture.assertion_failed",
            tenant_id=tid,
            run_id=run_id,
            step_index=exc.step_index,
            step_id=exc.step_id,
            assertion_kind=exc.assertion_kind,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "message": str(exc),
                "run_id": run_id,
                "step_index": exc.step_index,
                "step_id": exc.step_id,
                "assertion_kind": exc.assertion_kind,
                "expected": exc.expected,
                "actual": exc.actual,
                "diagnostic_artifact": exc.diagnostic_frame_path.name if exc.diagnostic_frame_path else None,
                "report_artifact": exc.report_path.name if exc.report_path else None,
            },
        ) from exc
    except dc.DemoCaptureError as exc:
        _raise_for_demo_error(exc)

    run_meta = store.get_run(tid, result["run_id"])
    payload = _sanitize_run(run_meta, include_verification=True)
    payload["provenance"] = {
        "source": dc.DEMO_PROVENANCE_SOURCE,
        "license": dc.DEMO_PROVENANCE_LICENSE,
        "author": dc.DEMO_PROVENANCE_AUTHOR,
    }
    audit("demo_capture.run_succeeded", tenant_id=tid, run_id=payload["run_id"], seed=body.seed)
    return payload


@router.get("/runs")
def list_demo_runs(
    tenant_id: TenantId,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, Any]]:
    """List demo capture runs belonging to the authenticated tenant."""
    store = _store()
    try:
        rows = store.list_runs(str(tenant_id))
    except dc.DemoCaptureError as exc:
        _raise_for_demo_error(exc)
    sliced = rows[offset : offset + limit]
    return [_sanitize_run(r, include_verification=False) for r in sliced]


@router.get("/runs/{run_id}")
def get_demo_run(run_id: str, tenant_id: TenantId) -> dict[str, Any]:
    """Inspect one owned demo capture run including artifacts and verification summary."""
    store = _store()
    try:
        run_meta = store.get_run(str(tenant_id), run_id)
    except dc.DemoCaptureError as exc:
        _raise_for_demo_error(exc)
    return _sanitize_run(run_meta, include_verification=True)


@router.get("/runs/{run_id}/timeline")
def get_demo_timeline(
    run_id: str,
    tenant_id: TenantId,
    variant: Literal["vertical", "landscape"] = Query(default="vertical"),
) -> dict[str, Any]:
    """Return the canonical Timeline JSON (with Asset Provenance) for an owned demo capture run."""
    store = _store()
    artifact = "timeline.json" if variant == "vertical" else "timeline_landscape.json"
    try:
        tl_path = store.get_artifact_path(str(tenant_id), run_id, artifact)
    except dc.DemoCaptureError as exc:
        _raise_for_demo_error(exc)
    return json.loads(tl_path.read_text(encoding="utf-8"))


@router.get("/runs/{run_id}/verify")
def get_demo_verify(run_id: str, tenant_id: TenantId) -> dict[str, Any]:
    """Return the ffprobe, audio volume, caption coverage, and control-in-frame verification report."""
    store = _store()
    try:
        verify_path = store.get_artifact_path(str(tenant_id), run_id, "verify.json")
    except dc.DemoCaptureError as exc:
        _raise_for_demo_error(exc)
    return _sanitize_verify_payload(json.loads(verify_path.read_text(encoding="utf-8")))


@router.get("/runs/{run_id}/artifacts/{artifact_name}")
def download_demo_artifact(run_id: str, artifact_name: str, tenant_id: TenantId) -> FileResponse:
    """Download a verified artifact from an owned demo capture run (strict 404 cross-tenant isolation)."""
    store = _store()
    try:
        resolved = store.get_artifact_path(str(tenant_id), run_id, artifact_name)
    except dc.DemoCaptureError as exc:
        _raise_for_demo_error(exc)
    media_type = (
        _ARTIFACT_MEDIA_TYPES.get(resolved.suffix.lower())
        or mimetypes.guess_type(resolved.name)[0]
        or "application/octet-stream"
    )
    return FileResponse(path=resolved, media_type=media_type, filename=resolved.name)
