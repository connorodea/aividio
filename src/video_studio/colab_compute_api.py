"""REST API for owner/internal-only Google Colab GPU compute backend.

Routes (all tenant-authenticated via `TenantId`; execution gated behind `VS_COLAB_ENABLED=true`):
  GET    /v1/colab/status
  GET    /v1/colab/models
  GET    /v1/colab/usage
  GET    /v1/colab/jobs
  GET    /v1/colab/jobs/{job_id}
  POST   /v1/colab/jobs/comfyui-image
  POST   /v1/colab/jobs/comfyui-video
  POST   /v1/colab/jobs/blender-render
  POST   /v1/colab/sessions/{session_id}/disconnect
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from video_studio import colab_compute as cc
from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings

router = APIRouter()


class ComfyImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: str = Field(default="flux.1-schnell", min_length=1, max_length=120)
    prompt: str = Field(min_length=1, max_length=2000)
    negative_prompt: str = Field(default="", max_length=1000)
    gpu_tier: Literal["T4", "L4", "A100", "H100"] | None = None
    width: int = Field(default=1024, ge=256, le=2048)
    height: int = Field(default=1024, ge=256, le=2048)
    steps: int = Field(default=4, ge=1, le=50)
    seed: int = Field(default=42, ge=0, le=2**31 - 1)
    workflow_override: dict[str, Any] | None = None
    auto_disconnect: bool | None = None


class ComfyVideoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: str = Field(default="wan-2.2-ti2v-5b", min_length=1, max_length=120)
    prompt: str = Field(min_length=1, max_length=2000)
    negative_prompt: str = Field(default="", max_length=1000)
    gpu_tier: Literal["T4", "L4", "A100", "H100"] | None = None
    width: int = Field(default=832, ge=256, le=1920)
    height: int = Field(default=480, ge=256, le=1920)
    frames: int = Field(default=49, ge=16, le=240)
    steps: int = Field(default=20, ge=4, le=50)
    seed: int = Field(default=42, ge=0, le=2**31 - 1)
    workflow_override: dict[str, Any] | None = None
    auto_disconnect: bool | None = None


class BlenderRenderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    blender_script: str = Field(min_length=5, max_length=100_000)
    gpu_tier: Literal["T4", "L4", "A100", "H100"] | None = None
    width: int = Field(default=1920, ge=320, le=3840)
    height: int = Field(default=1080, ge=240, le=2160)
    samples: int = Field(default=128, ge=8, le=1024)
    frames: int = Field(default=1, ge=1, le=600)
    checkpoints: bool = True
    auto_disconnect: bool | None = None


def _raise_colab(exc: Exception) -> None:
    if isinstance(exc, cc.ColabDisabledError):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    if isinstance(exc, cc.ColabForbiddenError):
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    if isinstance(exc, cc.ColabNotFoundError):
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    if isinstance(exc, (cc.ColabLicenseError, cc.ColabError)):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    raise exc


@router.get("/v1/colab/status")
def get_colab_status(tenant_id: TenantId) -> dict[str, Any]:
    return cc.colab_status(get_settings(), tenant_id)


@router.get("/v1/colab/models")
def get_colab_models(tenant_id: TenantId) -> dict[str, Any]:
    _ = tenant_id
    return {
        "models": cc.list_commercial_models(),
        "forbidden_examples": ["flux.1-dev", "flux-fill-dev", "bria-rmbg-2.0", "insightface"],
        "policy_notice": cc.INTENDED_USE_NOTICE,
    }


@router.get("/v1/colab/usage")
def get_colab_usage(tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    return cc.colab_usage_summary(db, tenant_id)


@router.get("/v1/colab/jobs")
def list_colab_jobs(tenant_id: TenantId, db: DbSession) -> list[dict[str, Any]]:
    return [cc.job_to_dict(r) for r in cc.list_colab_jobs(db, tenant_id)]


@router.get("/v1/colab/jobs/{job_id}")
def get_colab_job(job_id: uuid.UUID, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    try:
        row = cc.get_colab_job(db, tenant_id, job_id)
    except Exception as exc:
        _raise_colab(exc)
        raise
    return cc.job_to_dict(row)


@router.post("/v1/colab/jobs/comfyui-image", status_code=status.HTTP_201_CREATED)
def submit_colab_comfyui_image(body: ComfyImageRequest, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    try:
        row = cc.run_colab_job(
            db,
            tenant_id,
            kind="comfyui_image",
            model_id=body.model_id,
            gpu_tier=body.gpu_tier,
            prompt=body.prompt,
            negative_prompt=body.negative_prompt,
            width=body.width,
            height=body.height,
            steps=body.steps,
            seed=body.seed,
            workflow_override=body.workflow_override,
            auto_disconnect=body.auto_disconnect,
            settings=get_settings(),
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        _raise_colab(exc)
        raise
    return cc.job_to_dict(row)


@router.post("/v1/colab/jobs/comfyui-video", status_code=status.HTTP_201_CREATED)
def submit_colab_comfyui_video(body: ComfyVideoRequest, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    try:
        row = cc.run_colab_job(
            db,
            tenant_id,
            kind="comfyui_video",
            model_id=body.model_id,
            gpu_tier=body.gpu_tier,
            prompt=body.prompt,
            negative_prompt=body.negative_prompt,
            width=body.width,
            height=body.height,
            steps=body.steps,
            frames=body.frames,
            seed=body.seed,
            workflow_override=body.workflow_override,
            auto_disconnect=body.auto_disconnect,
            settings=get_settings(),
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        _raise_colab(exc)
        raise
    return cc.job_to_dict(row)


@router.post("/v1/colab/jobs/blender-render", status_code=status.HTTP_201_CREATED)
def submit_colab_blender_render(body: BlenderRenderRequest, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    try:
        row = cc.run_colab_job(
            db,
            tenant_id,
            kind="blender_cycles",
            model_id="blender-cycles-optix",
            gpu_tier=body.gpu_tier,
            width=body.width,
            height=body.height,
            samples=body.samples,
            frames=body.frames,
            checkpoints=body.checkpoints,
            blender_script=body.blender_script,
            auto_disconnect=body.auto_disconnect,
            settings=get_settings(),
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        _raise_colab(exc)
        raise
    return cc.job_to_dict(row)


@router.post("/v1/colab/sessions/{session_id}/disconnect")
def disconnect_colab_session(session_id: str, tenant_id: TenantId, db: DbSession) -> dict[str, Any]:
    try:
        res = cc.disconnect_colab_session(db, tenant_id, session_id, settings=get_settings())
        db.commit()
    except Exception as exc:
        db.rollback()
        _raise_colab(exc)
        raise
    return res
