"""List the authenticated workspace's Studio projects using the Descript API contract."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select, tuple_

from video_studio.api import DbSession, TenantId
from video_studio.db import StudioProject
from video_studio.descript_http import DescriptRoute, error_responses
from video_studio.descript_pagination import Pagination, Timestamp, decode_cursor, encode_cursor
from video_studio.studio_api import clean_folder

router = APIRouter(route_class=DescriptRoute)


class ProjectSummary(BaseModel):
    id: UUID
    name: str
    created_at: datetime
    updated_at: datetime
    folder_path: str | None = None


class ProjectPage(BaseModel):
    data: list[ProjectSummary]
    pagination: Pagination


@router.get("/projects", response_model_exclude_none=True, operation_id="listProjects", responses=error_responses(400))
def list_projects(
    tenant_id: TenantId,
    db: DbSession,
    name: str | None = None,
    folder_path: Annotated[str | None, Query(max_length=200)] = None,
    created_by: str | None = None,
    created_after: Timestamp | None = None,
    created_before: Timestamp | None = None,
    updated_after: Timestamp | None = None,
    updated_before: Timestamp | None = None,
    sort: Literal["name", "created_at", "updated_at", "last_viewed_at"] = "created_at",
    direction: Literal["asc", "desc"] = "desc",
    cursor: Annotated[str | None, Query(max_length=2048)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ProjectPage:
    """List directly matching projects. Creator and viewing history are unavailable in Studio."""
    if created_by is not None:
        raise HTTPException(400, "Filtering by created_by is unavailable.")
    if sort == "last_viewed_at":
        raise HTTPException(400, "Sorting by last_viewed_at is unavailable.")
    name = (name or "").lower()
    if "\0" in name:
        raise HTTPException(400, "Invalid project name filter.")
    if folder_path is not None:
        try:
            folder_path = clean_folder(folder_path)
        except ValueError as exc:
            raise HTTPException(400, "Invalid folder path.") from exc

    p = StudioProject
    query = select(p.id, p.name, p.folder, p.created_at, p.updated_at).where(
        p.tenant_id == tenant_id, p.deleted_at.is_(None)
    )
    if name:
        query = query.where(p.name.icontains(name, autoescape=True))
    if folder_path is not None:
        query = query.where(p.folder == folder_path)
    if created_after is not None:
        query = query.where(p.created_at > created_after)
    if created_before is not None:
        query = query.where(p.created_at < created_before)
    if updated_after is not None:
        query = query.where(p.updated_at > updated_after)
    if updated_before is not None:
        query = query.where(p.updated_at < updated_before)

    # Limit can vary between pages. All filters and the drive are part of the cursor's signature.
    filters = [
        str(tenant_id),
        sort,
        direction,
        name,
        folder_path,
        created_after,
        created_before,
        updated_after,
        updated_before,
    ]
    scope = hashlib.sha256(json.dumps(filters, default=str).encode()).digest()
    column = {"name": p.name, "created_at": p.created_at, "updated_at": p.updated_at}[sort]
    if cursor is not None:
        value, project_id = decode_cursor(cursor, scope, sort)
        key = tuple_(column, p.id)
        query = query.where(key > (value, project_id) if direction == "asc" else key < (value, project_id))
    order = (column.asc(), p.id.asc()) if direction == "asc" else (column.desc(), p.id.desc())
    rows = db.execute(query.order_by(*order).limit(limit + 1)).all()
    next_cursor = None
    if len(rows) > limit:
        rows.pop()
        next_cursor = encode_cursor(scope, getattr(rows[-1], sort), rows[-1].id)
    return ProjectPage(
        data=[
            ProjectSummary(
                id=r.id,
                name=r.name,
                created_at=r.created_at.astimezone(UTC),
                updated_at=r.updated_at.astimezone(UTC),
                folder_path=r.folder.strip("/") or None,
            )
            for r in rows
        ],
        pagination=Pagination(next_cursor=next_cursor),
    )
