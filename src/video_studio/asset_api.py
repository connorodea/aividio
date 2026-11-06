"""Tenant B-roll library: clips a tenant uploads are searched before stock (see asset_library).

POST   /v1/assets?filename=&tags=a,b&license=&author=   raw video bytes as the body
GET    /v1/assets                                       this tenant's clips
DELETE /v1/assets/{name}
"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from video_studio import asset_library as al
from video_studio.api import TenantId
from video_studio.config import get_settings
from video_studio.observability import audit

router = APIRouter()


class AssetOut(BaseModel):
    name: str
    size_bytes: int
    tags: list[str]
    license: str | None
    author: str | None


def _out(entry: al.ClipEntry) -> AssetOut:
    return AssetOut(**entry.__dict__)


@router.post("/v1/assets", status_code=status.HTTP_201_CREATED, response_model=AssetOut)
async def upload_asset(
    request: Request,
    tenant_id: TenantId,
    filename: Annotated[str, Query(min_length=5, max_length=200, description="ends in .mp4, .mov, .webm or .mkv")],
    tags: Annotated[str, Query(max_length=500, description="comma-separated words B-roll matches on")] = "",
    license: Annotated[str, Query(max_length=200, description="shown in the video's credits")] = "",
    author: Annotated[str, Query(max_length=200)] = "",
) -> AssetOut:
    """Add a clip (raw bytes as the request body) to this tenant's library. The words in its name are tags too."""
    s = get_settings()
    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > s.asset_max_bytes:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"clips are at most {s.asset_max_bytes} bytes")
    directory = al.library_dir(s.data_dir, tenant_id)
    try:
        entry = await run_in_threadpool(
            al.add_clip,
            directory,
            filename,
            bytes(data),
            [t for t in tags.split(",")],
            license or None,
            author or None,
            s.assets_per_tenant,
        )
    except (al.AssetExists, al.AssetLimit) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except al.AssetRejected as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    audit("asset.created", name=entry.name, size_bytes=entry.size_bytes)
    return _out(entry)


@router.get("/v1/assets", response_model=list[AssetOut])
def list_assets(tenant_id: TenantId) -> list[AssetOut]:
    return [_out(e) for e in al.list_clips(al.library_dir(get_settings().data_dir, tenant_id))]


@router.delete("/v1/assets/{name}", response_model=dict)
def delete_asset(name: str, tenant_id: TenantId) -> dict:
    try:
        al.remove_clip(al.library_dir(get_settings().data_dir, tenant_id), name)
    except FileNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "asset not found") from None
    audit("asset.deleted", name=name)
    return {"deleted": name}
