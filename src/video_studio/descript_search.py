"""Search visible Studio projects, their current cuts, and attached source uploads."""

import heapq
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from itertools import chain
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import AnyHttpUrl, BaseModel, BeforeValidator, Field
from sqlalchemy import JSON, String, case, cast, func, literal, or_, select
from sqlalchemy.orm import Session

from video_studio.api import DbSession, TenantId
from video_studio.config import get_settings
from video_studio.db import StudioProject, StudioProjectFolder
from video_studio.descript_drive_model import DriveFolder
from video_studio.descript_folder_contents import folder_files
from video_studio.descript_http import DescriptRoute, error_responses, project_url
from video_studio.descript_pagination import _utc_timestamp
from video_studio.edit_ops import Edl
from video_studio.media_library import list_media_items
from video_studio.studio.project_media import project_uploads, source_file
from video_studio.studio.transcript import Transcript, edited_words

router = APIRouter(route_class=DescriptRoute)
ResultType = Literal["project", "video", "image", "audio", "project_folder", "media_library_folder", "layout_pack"]
Match = Literal["name", "content", "visual"]
MEDIA_TYPES = {"video", "audio", "image"}
SUPPORTED = {"project", "project_folder", "media_library_folder", *MEDIA_TYPES}


class ProjectHit(BaseModel):
    type: Literal["project"]
    project_id: UUID
    name: str
    updated_at: datetime
    url: AnyHttpUrl


class MediaHit(BaseModel):
    type: Literal["video", "audio", "image"]
    asset_id: UUID
    project_id: UUID | None = None
    name: str
    location: Literal["project", "media_library"]
    updated_at: datetime
    url: AnyHttpUrl
    duration: float | None = None


class LibraryFolderHit(BaseModel):
    type: Literal["media_library_folder"]
    folder_id: UUID
    name: str
    location: Literal["media_library"]
    updated_at: datetime
    url: AnyHttpUrl


class ProjectFolderHit(BaseModel):
    type: Literal["project_folder"]
    folder_id: UUID
    name: str
    updated_at: datetime
    url: AnyHttpUrl


class SearchResponse(BaseModel):
    results: list[Annotated[ProjectHit | MediaHit | ProjectFolderHit | LibraryFolderHit, Field(discriminator="type")]]


def _bound(value: str, end: bool) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Expected an ISO date or timestamp.")
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return datetime.combine(date.fromisoformat(value), time.max if end else time.min, UTC)
    if not re.search(r"(?:[Zz]|[+-][0-9]{2}:[0-9]{2})$", value):
        value += "Z"
    return _utc_timestamp(value)


def _window(stmt, column, after, before):
    if after is not None:
        stmt = stmt.where(column >= after)
    if before is not None:
        stmt = stmt.where(column <= before)
    return stmt


def _text_candidate(column, term: str):
    # On a UTF-8 database with C collation, SQL lower() does not fold accented letters.
    # The caller verifies the exact substring in Python after narrowing to multibyte text.
    if not term.isascii():
        return func.octet_length(column) > func.char_length(column)
    # Unicode lowercase can also introduce ASCII (Kelvin sign -> k, dotted capital I -> i + dot).
    # Use a superset on C-locale databases. The caller still checks the original text in Python.
    if "k" in term or "i" in term:
        column = func.translate(column, "Kİ", "ki")
    return column.icontains(term, autoescape=True)


def _rank(needle: str, name: str) -> int:
    name = name.lower()
    if name == needle:
        return 0
    if name.startswith(needle):
        return 1
    return 2


def _projects(
    db: Session, tenant: UUID, term: str, matches: set[str], after, before
) -> Iterator[tuple[int, ProjectHit]]:
    p = StudioProject
    stmt = select(p.id, p.name, p.updated_at).where(p.tenant_id == tenant, p.deleted_at.is_(None))
    filters = [_text_candidate(p.name, term)] if "name" in matches else []
    if "content" in matches:
        # Fetch a full transcript only if an actual spoken word can contain the first search token.
        # Searching the serialized JSON also matches model IDs, timings, and object keys.
        words = p.transcript["words"]
        entries = func.json_array_elements(
            case((func.json_typeof(words) == "array", words), else_=cast(literal("[]"), JSON))
        ).table_valued("value")
        word = cast(entries.c.value.op("->>")(0), String)
        filters.append(select(1).select_from(entries).where(_text_candidate(word, term.split()[0])).exists())
        stmt = stmt.add_columns(p.transcript, p.edl)
    stmt = _window(stmt.where(or_(*filters)), p.updated_at, after, before)
    spoken_term = " ".join(term.split())
    for row in db.execute(stmt.execution_options(yield_per=64)):
        if "name" in matches and term in row.name.lower():
            rank = _rank(term, row.name)
        elif "content" in matches and row.transcript:
            words = Transcript.from_json(row.transcript).words
            if row.edl:
                words = (w for _, w in edited_words(Edl.from_json(row.edl), words))
            text = " ".join(" ".join(w.text for w in words).lower().split())
            if spoken_term not in text:
                continue
            rank = 3
        else:
            continue
        yield (
            rank,
            ProjectHit(
                type="project", project_id=row.id, name=row.name, updated_at=row.updated_at, url=project_url(row.id)
            ),
        )


def _media(db: Session, tenant: UUID, term: str, kinds: set[str], after, before) -> Iterator[tuple[int, MediaHit]]:
    stmt = project_uploads(tenant)
    cols = stmt.selected_columns
    stmt = stmt.where(_text_candidate(func.coalesce(cols.retained_name, cols.filename), term))
    for row in db.execute(_window(stmt, cols.updated_at, after, before).execution_options(yield_per=64)):
        source = source_file(row)
        if source.type in kinds and term in source.name.lower():
            yield (
                _rank(term, source.name),
                MediaHit(
                    **source.model_dump(),
                    location="project",
                    project_id=row.project_id,
                    updated_at=row.updated_at,
                    url=f"{project_url(row.project_id)}?asset={source.asset_id}",
                ),
            )


def _library_media(tenant: UUID, term: str, kinds: set[str], after, before) -> Iterator[tuple[int, MediaHit]]:
    settings = get_settings()
    for item in list_media_items(settings.data_dir, tenant, filename_contains=term):
        kind = item.timeline_asset_kind()
        if kind not in kinds or (after and item.created_at < after) or (before and item.created_at > before):
            continue
        yield (
            _rank(term, item.filename),
            MediaHit(
                type=kind,
                asset_id=item.media_id,
                name=item.filename,
                location="media_library",
                updated_at=item.created_at,
                url=f"{settings.web_origin}/library/{item.media_id}",
                duration=None if item.duration_ms is None or kind == "image" else item.duration_ms / 1000,
            ),
        )


def _project_folders(db, tenant, term, after, before):
    folder = StudioProjectFolder
    stmt = select(folder.id, folder.path, folder.updated_at).where(
        folder.tenant_id == tenant, folder.subtree_project_count > 0, _text_candidate(folder.path, term)
    )
    stmt = _window(stmt, folder.updated_at, after, before)
    origin = get_settings().web_origin
    for folder_id, path, stamp in db.execute(stmt.execution_options(yield_per=128)):
        name = path.rsplit("/", 1)[-1]
        if term in name.lower():
            yield (
                _rank(term, name),
                ProjectFolderHit(
                    type="project_folder",
                    folder_id=folder_id,
                    name=name,
                    updated_at=stamp,
                    url=f"{origin}/project-folders/{folder_id}",
                ),
            )


def _library_folders(db, tenant, term, after, before):
    stmt = select(DriveFolder).where(DriveFolder.tenant_id == tenant, _text_candidate(DriveFolder.path, term))
    for batch in db.scalars(stmt.execution_options(yield_per=128)).partitions():
        folders = [f for f in batch if term in f.path.rsplit("/", 1)[-1].lower()]
        if not folders:
            continue
        stamps = {f.id: f.updated_at for f in folders}
        for folder_id, _, _, _, stamp in folder_files(db, tenant, list(stamps)):
            stamps[folder_id] = max(stamps[folder_id], stamp)
        for folder in folders:
            stamp = stamps[folder.id]
            if (after and stamp < after) or (before and stamp > before):
                continue
            name = folder.path.rsplit("/", 1)[-1]
            yield (
                _rank(term, name),
                LibraryFolderHit(
                    type="media_library_folder",
                    location="media_library",
                    folder_id=folder.id,
                    name=name,
                    updated_at=stamp,
                    url=f"{get_settings().web_origin}/library/folders/{folder.id}",
                ),
            )


@router.get("/search", operation_id="search", response_model_exclude_none=True, responses=error_responses(400, 403))
def search(
    tenant_id: TenantId,
    db: DbSession,
    query: Annotated[str, Query(min_length=1)],
    updated_after: Annotated[datetime, BeforeValidator(lambda v: _bound(v, False))] | None = None,
    updated_before: Annotated[datetime, BeforeValidator(lambda v: _bound(v, True))] | None = None,
    owner: Annotated[list[UUID] | None, Query()] = None,
    types: Annotated[list[ResultType] | None, Query(alias="type")] = None,
    match: Annotated[list[Match] | None, Query()] = None,
    sort: Literal["relevance", "newest", "oldest"] = "relevance",
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> SearchResponse:
    """Find projects, media and folders by name, or projects by edited transcript."""
    term = query.strip().lower()
    if not term or "\0" in term:
        raise HTTPException(400, "A non-empty search query is required.")
    if updated_after and updated_before and updated_after > updated_before:
        raise HTTPException(400, "The end of the search window precedes its start.")
    if owner is not None:
        raise HTTPException(400, "Filtering by user ownership is unavailable.")
    kinds = set(types or SUPPORTED)
    if kinds - SUPPORTED:
        raise HTTPException(400, "Layout pack search is unavailable.")
    matches = set(match or ["name", "content"])
    if "visual" in matches:
        if len(matches) > 1:
            raise HTTPException(400, "Visual search cannot be combined with another match kind.")
        raise HTTPException(403, "Visual search is not available for this drive.")
    sources = []
    if "project" in kinds:
        sources.append(_projects(db, tenant_id, term, matches, updated_after, updated_before))
    if "project_folder" in kinds and "name" in matches:
        sources.append(_project_folders(db, tenant_id, term, updated_after, updated_before))
    if "media_library_folder" in kinds and "name" in matches:
        sources.append(_library_folders(db, tenant_id, term, updated_after, updated_before))
    if kinds & MEDIA_TYPES and "name" in matches:
        sources.append(_media(db, tenant_id, term, kinds, updated_after, updated_before))
        sources.append(_library_media(tenant_id, term, kinds, updated_after, updated_before))

    def order(item):
        rank, hit = item
        stamp = hit.updated_at if sort == "oldest" else datetime.max.replace(tzinfo=UTC) - hit.updated_at
        return (
            rank if sort == "relevance" else 0,
            stamp,
            hit.type,
            str(getattr(hit, "project_id", None) or ""),
            getattr(hit, "asset_id", None) or getattr(hit, "folder_id", None),
        )

    hits = heapq.nsmallest(limit, chain.from_iterable(sources), key=order)
    return SearchResponse(results=[hit for _, hit in hits])
