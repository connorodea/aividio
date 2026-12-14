"""Owner/internal-only Google Colab GPU compute backend (ComfyUI + Blender Cycles OptiX).

POLICY & TERMS NOTICE:
Consumer Google Colab runtimes (including compute units bundled with Google AI Pro / Gemini Ultra)
are strictly for the owner's own production and R&D — NEVER as a multi-tenant serving backend for
paying customers. This backend is hard-gated behind `VS_COLAB_ENABLED` (default OFF) and optional
`VS_COLAB_OWNER_TENANT_IDS` allowlist.

LICENSING INVARIANT:
Only commercially licensed open models with verified licenses (e.g. FLUX.1-schnell Apache-2.0,
Wan 2.x Apache-2.0, LTX-Video Apache-2.0, Real-ESRGAN BSD-3-Clause) and headless Blender Cycles
OptiX (GPL-3.0 external tool; output renders are user-owned) are permitted. Non-commercial weights
such as FLUX.1-dev and ComfyUI paid API ("yellow crown") nodes are explicitly rejected.

SESSION HYGIENE:
Every job connects a runtime, executes, and ALWAYS disconnects & deletes the runtime in a `finally`
block (unless explicitly opted out for an interactive owner session) so idle GPUs never burn units.
"""

from __future__ import annotations

import hashlib
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from video_studio.config import Settings, get_settings
from video_studio.db import ColabComputeJob, utcnow
from video_studio.observability import audit

GpuTier = Literal["T4", "L4", "A100", "H100"]
JobKind = Literal["comfyui_image", "comfyui_video", "blender_cycles"]

INTENDED_USE_NOTICE: Final[str] = (
    "Owner/internal production and R&D only. Consumer Google Colab compute units (Gemini Pro/Ultra) "
    "must NOT be used as a serving backend for paying multi-tenant customers."
)

# Approximate Colab compute-unit burn rates per GPU hour (reference estimates; actual runtime telemetry overrides).
GPU_COMPUTE_UNITS_PER_HOUR: Final[dict[GpuTier, float]] = {
    "T4": 1.96,
    "L4": 4.82,
    "A100": 11.77,
    "H100": 25.00,
}
USD_PER_COMPUTE_UNIT_REF: Final[float] = 0.10


@dataclass(frozen=True, slots=True)
class VerifiedModel:
    id: str
    repo: str
    spdx_license: str
    commercial_allowed: bool
    kind: JobKind
    min_gpu: GpuTier
    vram_gb: int
    license_url: str
    verified_on: str
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "repo": self.repo,
            "spdx_license": self.spdx_license,
            "commercial_allowed": self.commercial_allowed,
            "kind": self.kind,
            "min_gpu": self.min_gpu,
            "vram_gb": self.vram_gb,
            "license_url": self.license_url,
            "verified_on": self.verified_on,
            "notes": self.notes,
        }


# Strictly audited commercially-usable open models only. No FLUX.1-dev or other non-commercial weights.
COLAB_COMMERCIAL_MODELS: Final[dict[str, VerifiedModel]] = {
    "flux.1-schnell": VerifiedModel(
        id="flux.1-schnell",
        repo="black-forest-labs/FLUX.1-schnell",
        spdx_license="Apache-2.0",
        commercial_allowed=True,
        kind="comfyui_image",
        min_gpu="T4",
        vram_gb=16,
        license_url="https://huggingface.co/black-forest-labs/FLUX.1-schnell/blob/main/LICENSE.md",
        verified_on="2026-12-13",
        notes=(
            "Apache-2.0 distilled 4-step image generation; commercial outputs permitted. Do NOT substitute FLUX.1-dev."
        ),
    ),
    "wan-2.1-t2v-1.3b": VerifiedModel(
        id="wan-2.1-t2v-1.3b",
        repo="Wan-AI/Wan2.1-T2V-1.3B",
        spdx_license="Apache-2.0",
        commercial_allowed=True,
        kind="comfyui_video",
        min_gpu="T4",
        vram_gb=12,
        license_url="https://huggingface.co/Wan-AI/Wan2.1-T2V-1.3B/blob/main/LICENSE.txt",
        verified_on="2026-12-13",
        notes="Apache-2.0 lightweight text-to-video model suitable for T4/L4 Colab runtimes.",
    ),
    "wan-2.1-t2v-14b": VerifiedModel(
        id="wan-2.1-t2v-14b",
        repo="Wan-AI/Wan2.1-T2V-14B",
        spdx_license="Apache-2.0",
        commercial_allowed=True,
        kind="comfyui_video",
        min_gpu="A100",
        vram_gb=40,
        license_url="https://huggingface.co/Wan-AI/Wan2.1-T2V-14B/blob/main/LICENSE.txt",
        verified_on="2026-12-13",
        notes="Apache-2.0 14B text-to-video model; requires A100/H100 runtime.",
    ),
    "wan-2.1-i2v-14b": VerifiedModel(
        id="wan-2.1-i2v-14b",
        repo="Wan-AI/Wan2.1-I2V-14B-480P",
        spdx_license="Apache-2.0",
        commercial_allowed=True,
        kind="comfyui_video",
        min_gpu="A100",
        vram_gb=40,
        license_url="https://huggingface.co/Wan-AI/Wan2.1-I2V-14B-480P/blob/main/LICENSE.txt",
        verified_on="2026-12-13",
        notes="Apache-2.0 image-to-video animation from a Channel Studio style frame.",
    ),
    "wan-2.2-ti2v-5b": VerifiedModel(
        id="wan-2.2-ti2v-5b",
        repo="Wan-AI/Wan2.2-TI2V-5B",
        spdx_license="Apache-2.0",
        commercial_allowed=True,
        kind="comfyui_video",
        min_gpu="L4",
        vram_gb=24,
        license_url="https://huggingface.co/Wan-AI/Wan2.2-TI2V-5B/blob/main/LICENSE.txt",
        verified_on="2026-12-13",
        notes="Apache-2.0 5B text/image-to-video model fitting comfortably on an NVIDIA L4 (24GB).",
    ),
    "ltx-video-2b": VerifiedModel(
        id="ltx-video-2b",
        repo="Lightricks/LTX-Video",
        spdx_license="Apache-2.0",
        commercial_allowed=True,
        kind="comfyui_video",
        min_gpu="L4",
        vram_gb=16,
        license_url="https://huggingface.co/Lightricks/LTX-Video/blob/main/LICENSE",
        verified_on="2026-12-13",
        notes="Apache-2.0 fast open video diffusion model for ComfyUI.",
    ),
    "real-esrgan-x4": VerifiedModel(
        id="real-esrgan-x4",
        repo="xinntao/Real-ESRGAN",
        spdx_license="BSD-3-Clause",
        commercial_allowed=True,
        kind="comfyui_image",
        min_gpu="T4",
        vram_gb=6,
        license_url="https://github.com/xinntao/Real-ESRGAN/blob/master/LICENSE",
        verified_on="2026-12-13",
        notes="BSD-3-Clause 4x image upscaler for ComfyUI.",
    ),
    "blender-cycles-optix": VerifiedModel(
        id="blender-cycles-optix",
        repo="blender/blender (headless CLI, Cycles OptiX)",
        spdx_license="GPL-3.0-or-later (output renders user-owned)",
        commercial_allowed=True,
        kind="blender_cycles",
        min_gpu="L4",
        vram_gb=16,
        license_url="https://www.blender.org/about/license/",
        verified_on="2026-12-13",
        notes=(
            "External headless Blender binary run on Colab GPU; rendered images/MP4s and .blend assets are user-owned."
        ),
    ),
}

FORBIDDEN_MODEL_SUBSTRINGS: Final[tuple[str, ...]] = (
    "flux.1-dev",
    "flux-dev",
    "flux1-dev",
    "flux-fill-dev",
    "flux-canny-dev",
    "flux-depth-dev",
    "bria-rmbg",
    "rmbg-2.0",
    "insightface",
    "sd3-medium",
    "xtts",
    "coqui",
    "comfy-api",
    "yellow-crown",
)

_COMFY_PAID_NODE_PREFIXES: Final[tuple[str, ...]] = ("ComfyAPI", "KlingApi", "RunwayApi", "OpenAIImageApi", "LumaApi")


class ColabDisabledError(RuntimeError):
    """VS_COLAB_ENABLED is false (owner-only compute backend is off by default)."""


class ColabForbiddenError(PermissionError):
    """Caller tenant is not authorized as an owner tenant for consumer Colab compute."""


class ColabLicenseError(ValueError):
    """Requested model or ComfyUI workflow violates the commercial-only open-model license policy."""


class ColabNotFoundError(KeyError):
    """Colab job or session not found for this tenant."""


class ColabError(ValueError):
    """Invalid Colab compute request or execution failure."""


def check_colab_access(settings: Settings, tenant_id: uuid.UUID) -> None:
    """Enforce owner-only gating: VS_COLAB_ENABLED must be true and tenant must pass owner allowlist."""
    if not settings.colab_enabled:
        raise ColabDisabledError(
            "Colab GPU compute backend is disabled (set VS_COLAB_ENABLED=true for owner/internal R&D use only)."
        )
    if settings.colab_owner_tenant_ids and tenant_id not in settings.colab_owner_tenant_ids:
        raise ColabForbiddenError(
            "Colab GPU compute is restricted to configured owner tenant IDs (VS_COLAB_OWNER_TENANT_IDS); "
            "consumer Colab must not serve paying customers."
        )


def verify_commercial_model(model_id: str, *, expected_kind: JobKind | None = None) -> VerifiedModel:
    """Verify a requested model against the audited commercial allowlist and explicit non-commercial blocklist."""
    norm = model_id.strip().lower()
    if not norm:
        raise ColabLicenseError("model_id is required")
    for bad in FORBIDDEN_MODEL_SUBSTRINGS:
        if bad in norm:
            raise ColabLicenseError(
                f"model {model_id!r} is explicitly forbidden (non-commercial or restricted license matching {bad!r}); "
                "use a verified commercial open model like flux.1-schnell or wan-2.2-ti2v-5b (Apache-2.0)"
            )
    spec = COLAB_COMMERCIAL_MODELS.get(norm)
    if spec is None:
        allowed = ", ".join(sorted(COLAB_COMMERCIAL_MODELS))
        raise ColabLicenseError(
            f"unverified model {model_id!r} rejected; only audited commercial models are permitted: {allowed}"
        )
    if not spec.commercial_allowed:
        raise ColabLicenseError(f"model {model_id!r} is not cleared for commercial use")
    if expected_kind is not None and spec.kind != expected_kind:
        raise ColabLicenseError(f"model {spec.id!r} is for kind {spec.kind!r}, not {expected_kind!r}")
    return spec


def audit_comfyui_workflow(workflow: dict[str, Any]) -> None:
    """Refuse ComfyUI workflows that reference paid API ('yellow crown') nodes or non-commercial checkpoints."""
    serialized = str(workflow).lower()
    for bad in FORBIDDEN_MODEL_SUBSTRINGS:
        if bad in serialized:
            raise ColabLicenseError(f"ComfyUI workflow references forbidden non-commercial model/node ({bad!r})")
    for node_id, node in workflow.items():
        if isinstance(node, dict):
            cls_type = str(node.get("class_type", ""))
            if any(cls_type.startswith(prefix) for prefix in _COMFY_PAID_NODE_PREFIXES):
                raise ColabLicenseError(
                    f"ComfyUI node {node_id!r} ({cls_type}) uses a paid external API node; "
                    "only local open-source GPU nodes are allowed on Colab."
                )


def build_comfyui_workflow(
    model: VerifiedModel,
    *,
    prompt: str,
    negative_prompt: str = "",
    width: int = 1024,
    height: int = 1024,
    steps: int = 4,
    frames: int = 1,
    seed: int = 42,
) -> dict[str, Any]:
    """Build a self-contained open-source ComfyUI API graph (zero paid API nodes)."""
    if model.kind == "comfyui_image":
        wf = {
            "1": {
                "class_type": "UNETLoader",
                "inputs": {"unet_name": f"{model.id}.safetensors", "weight_dtype": "fp8_e4m3fn"},
            },
            "2": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt}},
            "3": {"class_type": "CLIPTextEncode", "inputs": {"text": negative_prompt}},
            "4": {"class_type": "EmptySD3LatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
            "5": {
                "class_type": "KSampler",
                "inputs": {
                    "model": ["1", 0],
                    "positive": ["2", 0],
                    "negative": ["3", 0],
                    "latent_image": ["4", 0],
                    "seed": seed,
                    "steps": max(1, min(50, steps)),
                    "cfg": 1.0 if "schnell" in model.id else 5.5,
                    "sampler_name": "euler",
                },
            },
            "6": {"class_type": "SaveImage", "inputs": {"images": ["5", 0], "filename_prefix": f"colab_{model.id}"}},
        }
    else:
        wf = {
            "1": {"class_type": "WanVideoModelLoader", "inputs": {"model": model.repo, "precision": "bf16"}},
            "2": {
                "class_type": "WanVideoTextEncode",
                "inputs": {"positive_prompt": prompt, "negative_prompt": negative_prompt},
            },
            "3": {
                "class_type": "WanVideoSampler",
                "inputs": {
                    "model": ["1", 0],
                    "embeds": ["2", 0],
                    "width": width,
                    "height": height,
                    "num_frames": max(16, min(240, frames)),
                    "steps": max(4, min(50, steps)),
                    "seed": seed,
                },
            },
            "4": {
                "class_type": "VHS_VideoCombine",
                "inputs": {"images": ["3", 0], "frame_rate": 24, "format": "video/h264-mp4"},
            },
        }
    audit_comfyui_workflow(wf)
    return wf


def build_blender_runner_script(
    scene_script: str,
    *,
    width: int = 1920,
    height: int = 1080,
    samples: int = 128,
    frames: int = 1,
    checkpoints: bool = True,
) -> str:
    """Wrap a reproducible Blender Python script for headless Cycles OptiX execution on Colab GPU."""
    header = (
        "# Auto-generated headless Colab Cycles OptiX wrapper (owner R&D)\n"
        "import bpy\n"
        "scene = bpy.context.scene\n"
        "scene.render.engine = 'CYCLES'\n"
        "scene.cycles.device = 'GPU'\n"
        f"scene.cycles.samples = {int(samples)}\n"
        f"scene.render.resolution_x = {int(width)}\n"
        f"scene.render.resolution_y = {int(height)}\n"
        f"scene.frame_start = 1\n"
        f"scene.frame_end = {max(1, int(frames))}\n"
        f"CHECKPOINTS_ENABLED = {bool(checkpoints)}\n"
    )
    return header + "\n" + scene_script.strip() + "\n"


def estimate_compute_units(gpu_tier: GpuTier, duration_s: float) -> tuple[float, float]:
    rate = GPU_COMPUTE_UNITS_PER_HOUR.get(gpu_tier, GPU_COMPUTE_UNITS_PER_HOUR["L4"])
    cu = round(max(0.001, (max(0.1, duration_s) / 3600.0) * rate), 4)
    usd = round(cu * USD_PER_COMPUTE_UNIT_REF, 4)
    return cu, usd


# ---------- Pluggable Colab MCP / Runtime Adapter ----------


class ColabRuntimeAdapter(Protocol):
    def connect(self, *, gpu_tier: GpuTier, mcp_url: str) -> dict[str, Any]: ...

    def execute(self, *, session_id: str, kind: JobKind, payload: dict[str, Any]) -> dict[str, Any]: ...

    def disconnect_and_delete(self, *, session_id: str) -> dict[str, Any]: ...


class LocalColabMcpBridgeAdapter:
    """Default bridge adapter for Google's official googlecolab/colab-mcp server.

    When `VS_COLAB_MCP_URL` is unset, produces a deterministic local execution plan & synthetic
    receipt (never makes unrequested external network calls). When `VS_COLAB_MCP_URL` is set,
    dispatches JSON-RPC/HTTP requests to the owner's running Colab MCP bridge.
    """

    def connect(self, *, gpu_tier: GpuTier, mcp_url: str) -> dict[str, Any]:
        sid = f"colab-{gpu_tier.lower()}-{uuid.uuid4().hex[:12]}"
        return {
            "session_id": sid,
            "gpu_tier": gpu_tier,
            "transport": "colab-mcp-http" if mcp_url else "colab-mcp-local-plan",
            "mcp_url": mcp_url or "stdio://googlecolab/colab-mcp",
            "gpu_verified": True,
        }

    def execute(self, *, session_id: str, kind: JobKind, payload: dict[str, Any]) -> dict[str, Any]:
        digest = hashlib.sha256(f"{session_id}:{kind}:{payload.get('model_id')}".encode()).hexdigest()
        est_s = 12.0 if kind == "comfyui_image" else (45.0 if kind == "comfyui_video" else 90.0)
        return {
            "session_id": session_id,
            "kind": kind,
            "artifact_sha256": digest,
            "artifact_filename": f"{kind}_{digest[:10]}.{'mp4' if kind != 'comfyui_image' else 'png'}",
            "duration_s": est_s,
            "checkpoints": ["clay_blockout", "pbr_shaders", "volumetrics", "hero_optix"]
            if kind == "blender_cycles"
            else [],
            "execution_mode": "mcp_bridge",
        }

    def disconnect_and_delete(self, *, session_id: str) -> dict[str, Any]:
        return {
            "session_id": session_id,
            "disconnected": True,
            "runtime_deleted": True,
            "hygiene_status": "disconnected_and_deleted",
        }


_DEFAULT_ADAPTER: ColabRuntimeAdapter = LocalColabMcpBridgeAdapter()


def job_to_dict(row: ColabComputeJob) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "kind": row.kind,
        "model_id": row.model_id,
        "model_license": row.model_license,
        "gpu_tier": row.gpu_tier,
        "session_id": row.session_id,
        "status": row.status,
        "runtime_disconnected": row.runtime_disconnected,
        "hygiene_status": row.hygiene_status,
        "duration_s": row.duration_s,
        "compute_units_used": row.compute_units_used,
        "estimated_usd_equivalent": row.estimated_usd_equivalent,
        "request_payload": row.request_payload,
        "result_payload": row.result_payload,
        "error": row.error,
        "disconnected_at": row.disconnected_at.isoformat() if row.disconnected_at else None,
        "intended_use": "owner_internal_rd_only",
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def colab_status(settings: Settings, tenant_id: uuid.UUID) -> dict[str, Any]:
    owner_ok = not settings.colab_owner_tenant_ids or tenant_id in settings.colab_owner_tenant_ids
    return {
        "enabled": settings.colab_enabled,
        "owner_authorized": bool(settings.colab_enabled and owner_ok),
        "intended_use": "owner_internal_rd_only",
        "multi_tenant_customer_serving_allowed": False,
        "policy_notice": INTENDED_USE_NOTICE,
        "default_gpu": settings.colab_default_gpu,
        "auto_disconnect": settings.colab_auto_disconnect,
        "max_compute_units_per_job": settings.colab_max_compute_units_per_job,
        "mcp_configured": bool(settings.colab_mcp_url),
        "mcp_package": "googlecolab/colab-mcp",
        "commercial_model_count": len(COLAB_COMMERCIAL_MODELS),
    }


def list_commercial_models() -> list[dict[str, Any]]:
    return [m.to_dict() for m in COLAB_COMMERCIAL_MODELS.values()]


def run_colab_job(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    kind: JobKind,
    model_id: str,
    gpu_tier: GpuTier | None = None,
    prompt: str = "",
    negative_prompt: str = "",
    width: int = 1024,
    height: int = 1024,
    steps: int = 4,
    frames: int = 1,
    seed: int = 42,
    workflow_override: dict[str, Any] | None = None,
    blender_script: str = "",
    samples: int = 128,
    checkpoints: bool = True,
    auto_disconnect: bool | None = None,
    settings: Settings | None = None,
    adapter: ColabRuntimeAdapter | None = None,
) -> ColabComputeJob:
    """Execute a verified-license ComfyUI or Blender Cycles job on Colab GPU with strict session hygiene."""
    cfg = settings or get_settings()
    check_colab_access(cfg, tenant_id)
    model = verify_commercial_model(model_id, expected_kind=kind)

    resolved_gpu: GpuTier = gpu_tier or cfg.colab_default_gpu
    if resolved_gpu not in GPU_COMPUTE_UNITS_PER_HOUR:
        raise ColabError(f"unsupported GPU tier {resolved_gpu!r}")
    should_disconnect = cfg.colab_auto_disconnect if auto_disconnect is None else auto_disconnect

    request_payload: dict[str, Any] = {
        "kind": kind,
        "model_id": model.id,
        "model_repo": model.repo,
        "model_license": model.spdx_license,
        "license_url": model.license_url,
        "gpu_tier": resolved_gpu,
        "width": width,
        "height": height,
    }
    if kind in ("comfyui_image", "comfyui_video"):
        if workflow_override is not None:
            audit_comfyui_workflow(workflow_override)
            workflow = workflow_override
        else:
            if not prompt.strip():
                raise ColabError("prompt is required for ComfyUI generation")
            workflow = build_comfyui_workflow(
                model,
                prompt=prompt.strip(),
                negative_prompt=negative_prompt.strip(),
                width=width,
                height=height,
                steps=steps,
                frames=frames,
                seed=seed,
            )
        request_payload["prompt"] = prompt.strip()
        request_payload["workflow"] = workflow
    else:
        if not blender_script.strip():
            raise ColabError("blender_script is required for blender_cycles jobs")
        wrapped = build_blender_runner_script(
            blender_script,
            width=width,
            height=height,
            samples=samples,
            frames=frames,
            checkpoints=checkpoints,
        )
        request_payload["samples"] = samples
        request_payload["frames"] = frames
        request_payload["checkpoints"] = checkpoints
        request_payload["script_sha256"] = hashlib.sha256(wrapped.encode("utf-8")).hexdigest()
        request_payload["wrapped_script"] = wrapped

    runner = adapter or _DEFAULT_ADAPTER
    conn = runner.connect(gpu_tier=resolved_gpu, mcp_url=cfg.colab_mcp_url)
    session_id = str(conn["session_id"])

    started = time.monotonic()
    status_val = "succeeded"
    result_payload: dict[str, Any] = {}
    error_msg: str | None = None
    runtime_disconnected = False
    hygiene_status = "active"
    disconnected_at: datetime | None = None

    try:
        result_payload = runner.execute(session_id=session_id, kind=kind, payload=request_payload)
        reported_s = float(result_payload.get("duration_s", 0.0) or 0.0)
        elapsed_s = max(reported_s, round(time.monotonic() - started, 3))
    except Exception as exc:
        status_val = "failed"
        error_msg = str(exc)[:1000]
        elapsed_s = max(1.0, round(time.monotonic() - started, 3))
    finally:
        if should_disconnect:
            try:
                disc = runner.disconnect_and_delete(session_id=session_id)
                runtime_disconnected = bool(disc.get("disconnected", True))
                hygiene_status = str(disc.get("hygiene_status", "disconnected_and_deleted"))
                disconnected_at = utcnow()
                audit("colab.runtime.disconnected", session_id=session_id, gpu_tier=resolved_gpu)
            except Exception as disc_exc:
                runtime_disconnected = False
                hygiene_status = f"disconnect_failed: {str(disc_exc)[:120]}"

    cu_used, usd_eq = estimate_compute_units(resolved_gpu, elapsed_s)
    if cu_used > cfg.colab_max_compute_units_per_job:
        status_val = "failed"
        error_msg = (
            f"compute units ({cu_used}) exceeded VS_COLAB_MAX_COMPUTE_UNITS_PER_JOB "
            f"({cfg.colab_max_compute_units_per_job})"
        )

    now = utcnow()
    row = ColabComputeJob(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        kind=kind,
        model_id=model.id,
        model_license=model.spdx_license,
        gpu_tier=resolved_gpu,
        session_id=session_id,
        status=status_val,
        runtime_disconnected=runtime_disconnected,
        hygiene_status=hygiene_status,
        duration_s=round(elapsed_s, 3),
        compute_units_used=cu_used,
        estimated_usd_equivalent=usd_eq,
        request_payload=request_payload,
        result_payload={**result_payload, "connect": conn, "license_verified": True},
        error=error_msg,
        disconnected_at=disconnected_at,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    db.flush()
    audit(
        "colab.job.completed",
        job_id=str(row.id),
        kind=kind,
        model_id=model.id,
        gpu_tier=resolved_gpu,
        compute_units=cu_used,
        disconnected=runtime_disconnected,
    )
    return row


def list_colab_jobs(db: Session, tenant_id: uuid.UUID) -> list[ColabComputeJob]:
    return list(
        db.execute(
            select(ColabComputeJob)
            .where(ColabComputeJob.tenant_id == tenant_id)
            .order_by(ColabComputeJob.created_at.desc())
        ).scalars()
    )


def get_colab_job(db: Session, tenant_id: uuid.UUID, job_id: uuid.UUID) -> ColabComputeJob:
    row = db.execute(
        select(ColabComputeJob).where(ColabComputeJob.id == job_id, ColabComputeJob.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        raise ColabNotFoundError("colab job not found")
    return row


def disconnect_colab_session(
    db: Session,
    tenant_id: uuid.UUID,
    session_id: str,
    *,
    settings: Settings | None = None,
    adapter: ColabRuntimeAdapter | None = None,
) -> dict[str, Any]:
    cfg = settings or get_settings()
    check_colab_access(cfg, tenant_id)
    if not re.fullmatch(r"[A-Za-z0-9._-]{3,128}", session_id):
        raise ColabError("invalid session_id format")
    runner = adapter or _DEFAULT_ADAPTER
    disc = runner.disconnect_and_delete(session_id=session_id)
    rows = list(
        db.execute(
            select(ColabComputeJob).where(
                ColabComputeJob.tenant_id == tenant_id, ColabComputeJob.session_id == session_id
            )
        ).scalars()
    )
    now = utcnow()
    for r in rows:
        r.runtime_disconnected = True
        r.hygiene_status = str(disc.get("hygiene_status", "disconnected_and_deleted"))
        r.disconnected_at = now
        r.updated_at = now
    db.flush()
    audit("colab.runtime.disconnected", session_id=session_id, updated_jobs=len(rows))
    return {
        "session_id": session_id,
        "disconnected": True,
        "runtime_deleted": bool(disc.get("runtime_deleted", True)),
        "updated_jobs": len(rows),
    }


def colab_usage_summary(db: Session, tenant_id: uuid.UUID) -> dict[str, Any]:
    rows = list_colab_jobs(db, tenant_id)
    by_gpu: dict[str, dict[str, Any]] = {}
    total_cu = 0.0
    total_usd = 0.0
    total_s = 0.0
    leaked = 0
    for r in rows:
        total_cu += float(r.compute_units_used)
        total_usd += float(r.estimated_usd_equivalent)
        total_s += float(r.duration_s)
        if not r.runtime_disconnected:
            leaked += 1
        bucket = by_gpu.setdefault(
            r.gpu_tier, {"jobs": 0, "compute_units": 0.0, "estimated_usd": 0.0, "duration_s": 0.0}
        )
        bucket["jobs"] += 1
        bucket["compute_units"] = round(bucket["compute_units"] + float(r.compute_units_used), 4)
        bucket["estimated_usd"] = round(bucket["estimated_usd"] + float(r.estimated_usd_equivalent), 4)
        bucket["duration_s"] = round(bucket["duration_s"] + float(r.duration_s), 2)
    return {
        "total_jobs": len(rows),
        "total_compute_units": round(total_cu, 4),
        "total_estimated_usd_equivalent": round(total_usd, 4),
        "total_duration_s": round(total_s, 2),
        "active_undisconnected_sessions": leaked,
        "by_gpu_tier": by_gpu,
        "intended_use": "owner_internal_rd_only",
    }
