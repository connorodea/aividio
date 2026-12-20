"""The style catalog routes (docs/API.md). Shared by every tenant; the key only proves who is asking.

GET  /v1/catalog/models
GET  /v1/catalog/types
GET  /v1/catalog/types/{id}
POST /v1/catalog/types/{id}/make-like
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from video_studio import catalog
from video_studio.api import TenantId

router = APIRouter()


class MakeLikeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: str | None = Field(default=None, max_length=500)


@router.get("/v1/catalog/models")
def catalog_models(_tenant_id: TenantId) -> list[dict]:
    return catalog.list_models()


@router.get("/v1/catalog/types")
def catalog_types(_tenant_id: TenantId) -> list[dict]:
    return catalog.list_types()


@router.get("/v1/catalog/types/{id}")
def catalog_type(id: str, _tenant_id: TenantId) -> dict:
    try:
        return catalog.type_detail(id, catalog.load_references())
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from None


@router.post("/v1/catalog/types/{id}/make-like")
def catalog_make_like(id: str, _tenant_id: TenantId, body: MakeLikeIn | None = None) -> dict:
    try:
        return catalog.make_like(id, body.topic if body else None)
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from None
