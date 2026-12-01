"""Export the current Studio cut in the public editing API's document formats."""

from __future__ import annotations

import re
import uuid
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat

from video_studio.api import DbSession, TenantId
from video_studio.descript_http import DescriptRoute, OptionalField, error_responses, project_url
from video_studio.edit_ops import Edl
from video_studio.studio import transcript
from video_studio.studio.document_export import MEDIA_TYPES, render_document
from video_studio.studio.markers import output_markers
from video_studio.studio_api import owned_project

router = APIRouter(route_class=DescriptRoute)
Format = Literal["txt", "markdown", "html", "rtf", "docx", "srt"]


class Timecodes(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    frequency_seconds: OptionalField[Annotated[StrictFloat, Field(gt=0)]] = None
    on_paragraphs: StrictBool = False
    on_speakers: StrictBool = False
    on_markers: StrictBool = False
    offset_seconds: StrictFloat = 0.0


class ExportTranscript(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: uuid.UUID
    composition_id: OptionalField[Annotated[str, Field(min_length=1, max_length=2048)]] = None
    format: Format
    include_speaker_labels: Literal["off", "changes", "every_paragraph"] = "changes"
    include_markers: StrictBool = False
    timecodes: OptionalField[Timecodes] = None


def _select_composition(project_id: uuid.UUID, reference: str | None, *, missing_status: int = 400) -> None:
    """A Studio project has one composition, identified by the project's UUID."""
    if reference is None:
        return
    token = reference
    if "://" in reference:
        try:
            parsed = urlsplit(reference)
        except ValueError:
            raise HTTPException(400, "Invalid composition URL.") from None
        studio = urlsplit(project_url(project_id))
        parts = parsed.path.strip("/").split("/")
        if parsed.scheme == "https" and parsed.netloc.lower() == "web.descript.com":
            if len(parts) != 2 or parts[0].lower() != str(project_id):
                raise HTTPException(400, "Invalid composition URL for this project.")
            token = parts[1]
        elif (parsed.scheme, parsed.netloc.lower(), parsed.path.lower()) == (
            studio.scheme,
            studio.netloc.lower(),
            studio.path.lower(),
        ):
            selections = parse_qs(parsed.query, keep_blank_values=True).get("composition", [str(project_id)])
            if len(selections) != 1:
                raise HTTPException(400, "Select one composition.")
            token = selections[0]
        else:
            raise HTTPException(400, "Invalid composition URL for this project.")
    token = token.lower()
    if token == str(project_id) or (re.fullmatch(r"[0-9a-f]{5}", token) and token == project_id.hex[:5]):
        return
    if missing_status != 400 and not re.fullmatch(r"[a-f0-9]{5}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", token):
        raise HTTPException(400, "Invalid composition identifier.")
    raise HTTPException(missing_status, "Unknown composition in this project.")


@router.post(
    "/export/transcript",
    response_class=Response,
    operation_id="exportTranscript",
    responses={
        **error_responses(400, 403),
        200: {
            "content": {
                mime: {"schema": {"type": "string", **({"format": "binary"} if fmt == "docx" else {})}}
                for fmt, mime in MEDIA_TYPES.items()
            },
            "headers": {
                "Content-Disposition": {"schema": {"type": "string"}},
                "X-Composition-Id": {"schema": {"type": "string", "format": "uuid"}},
            },
        },
    },
)
def export_transcript(body: ExportTranscript, tenant_id: TenantId, db: DbSession) -> Response:
    try:
        project = owned_project(db, tenant_id, body.project_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        raise HTTPException(403, "No access to this project.") from None
    _select_composition(project.id, body.composition_id)
    if project.transcript is None:
        raise HTTPException(400, "Transcribe the project before exporting.")
    source = transcript.Transcript.from_json(project.transcript)
    words = source.words
    labels = source.speaker_labels
    duration = project.duration_ms
    if project.edl is not None:
        cut = Edl.from_json(project.edl)
        duration = cut.duration_ms
        kept = transcript.edited_words(cut, words)
        words = [word for _, word in kept]
        if labels is not None:
            labels = tuple(labels[i] for i, _ in kept)
    timing = body.timecodes or Timecodes()
    try:
        content, media_type = render_document(
            words,
            body.format,
            speaker_labels=labels,
            speaker_mode=body.include_speaker_labels,
            on_speakers=timing.on_speakers,
            frequency_seconds=timing.frequency_seconds,
            on_paragraphs=timing.on_paragraphs,
            offset_seconds=timing.offset_seconds,
            markers=output_markers(project) if body.include_markers or timing.on_markers else (),
            include_markers=body.include_markers,
            on_markers=timing.on_markers,
            duration_ms=duration,
        )
    except ValueError as exc:
        raise HTTPException(400, "Invalid timecode settings.") from exc
    suffix = "md" if body.format == "markdown" else body.format
    return Response(
        content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="transcript.{suffix}"',
            "X-Composition-Id": str(project.id),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
