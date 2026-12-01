"""Browse the direct members of a workspace project folder."""

from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import literal, select, tuple_
from sqlalchemy.orm import Session

from video_studio.db import StudioProject, StudioProjectFolder
from video_studio.descript_pagination import decode_cursor, encode_cursor


class ProjectEntry(BaseModel):
    id: UUID
    name: str


class FolderEntry(ProjectEntry):
    path: str


class FolderPage(FolderEntry):
    folders: list[FolderEntry]
    projects: list[ProjectEntry]
    next_cursor: str | None


def folder_page(db: Session, tenant_id: UUID, folder_id: UUID, cursor: str | None, limit: int) -> FolderPage:
    folder = StudioProjectFolder
    project = StudioProject
    path = db.scalar(
        select(folder.path).where(
            folder.tenant_id == tenant_id, folder.id == folder_id, folder.subtree_project_count > 0
        )
    )
    if path is None:
        raise HTTPException(404, "Project folder not found.")

    children = select(literal("f").label("kind"), folder.path.label("sort_name"), folder.id.label("member_id")).where(
        folder.tenant_id == tenant_id, folder.parent_path == path, folder.subtree_project_count > 0
    )
    projects = select(literal("p"), project.name, project.id).where(
        project.tenant_id == tenant_id, project.folder == path, project.deleted_at.is_(None)
    )
    members = children.union_all(projects).subquery()
    keys = (members.c.kind, members.c.sort_name, members.c.member_id)
    page = select(*keys)
    scope = f"studio-project-folder:{tenant_id}:{folder_id}".encode()
    if cursor is not None:
        position, member_id = decode_cursor(cursor, scope, "text")
        page = page.where(tuple_(*keys) > (position[0], position[1:], member_id))
    rows = db.execute(page.order_by(*keys).limit(limit + 1)).all()
    next_cursor = None
    if len(rows) > limit:
        rows.pop()
        kind, sort_name, last_id = rows[-1]
        next_cursor = encode_cursor(scope, kind + sort_name, last_id)
    return FolderPage(
        id=folder_id,
        name=path.rsplit("/", 1)[-1],
        path=path,
        folders=[
            FolderEntry(id=member_id, path=name, name=name.rsplit("/", 1)[-1])
            for kind, name, member_id in rows
            if kind == "f"
        ],
        projects=[ProjectEntry(id=member_id, name=name) for kind, name, member_id in rows if kind == "p"],
        next_cursor=next_cursor,
    )
