"""HTTP API & Web Dashboard for clip-machine + Grok-style Clip Bot.

Preserves legacy endpoints:
  - POST /clips, GET /clips/{job_id}, GET /clips/{job_id}/download, GET /healthz

Adds Grok-style Clip Bot endpoints & Web UI:
  - GET  /                                  (Clip Bot Studio dashboard)
  - POST /v1/clipbot/runs                   (queue multi-bot clipping run; ?sync=true runs inline)
  - GET  /v1/clipbot/runs/{job_id}          (poll run status + created draft IDs)
  - GET  /v1/clipbot/drafts                 (list draft clips in review queue)
  - GET  /v1/clipbot/drafts/{id}            (inspect single draft + QA + virality)
  - GET  /v1/clipbot/drafts/{id}/video      (stream 9:16 MP4 preview)
  - GET  /v1/clipbot/drafts/{id}/srt        (download verbatim .srt captions)
  - POST /v1/clipbot/drafts/{id}/review     (approve / reject draft — never auto-publishes)
  - POST /v1/clipbot/drafts/{id}/trim       (trim start_ms/end_ms & re-render verbatim clip)
  - POST /v1/clipbot/drafts/{id}/handoff    (hand off APPROVED clip to Notion or signed Webhook)
  - GET/POST/DELETE /v1/clipbot/watchlists  (24/7 channel/podcast scouting routines)
"""

from __future__ import annotations

import os
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Annotated, Literal, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from clipbot.handoff import HandoffError
from clipbot.models import ASRProviderName, CaptionStyleName, LayoutMode, PipelineRunRequest, WatchlistRecord
from clipbot.pipeline import ClipBotPipeline
from clipmaker import build_video, download_clip

OUTPUT_DIR = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", Path(__file__).parent / "outputs"))
DASHBOARD_HTML = Path(__file__).parent / "clipbot" / "dashboard.html"

app = FastAPI(title="clip-machine & Clip Bot API", version="0.2.0")
jobs: dict[str, dict] = {}
clipbot_jobs: dict[str, dict] = {}


def _output_dir() -> Path:
    out_dir = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", OUTPUT_DIR))
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def get_pipeline() -> ClipBotPipeline:
    return ClipBotPipeline(_output_dir())


# ---------- Legacy manual quote-clip endpoints ----------


class ClipRequest(BaseModel):
    url: str
    start: str
    end: str
    hashtags: str
    quote: str
    highlight: Optional[str] = None


def _run_job(job_id: str, req: ClipRequest) -> None:
    jobs[job_id]["status"] = "running"
    try:
        output = _output_dir() / f"{job_id}.mp4"
        with tempfile.TemporaryDirectory() as td:
            trimmed = Path(td) / "trimmed.mp4"
            download_clip(req.url, req.start, req.end, trimmed)
            build_video(trimmed, req.hashtags, req.quote, req.highlight, output)
        jobs[job_id].update(status="done", output=str(output))
    except Exception as e:
        jobs[job_id].update(status="failed", error=str(e))


@app.get("/", response_class=HTMLResponse)
def dashboard() -> HTMLResponse:
    return HTMLResponse(DASHBOARD_HTML.read_text(encoding="utf-8"))


@app.post("/clips")
def create_clip(req: ClipRequest) -> dict:
    job_id = uuid.uuid4().hex
    jobs[job_id] = {"status": "queued"}
    threading.Thread(target=_run_job, args=(job_id, req), daemon=True).start()
    return {"job_id": job_id, "status": "queued"}


@app.get("/clips/{job_id}")
def get_status(job_id: str) -> dict:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return {"job_id": job_id, **{k: v for k, v in job.items() if k != "output"}}


@app.get("/clips/{job_id}/download")
def download(job_id: str) -> FileResponse:
    job = jobs.get(job_id)
    if not job or job.get("status") != "done":
        raise HTTPException(404, "not ready")
    return FileResponse(job["output"], media_type="video/mp4", filename=f"{job_id}.mp4")


@app.get("/healthz")
def health() -> dict:
    return {"ok": True}


# ---------- Grok-style Clip Bot endpoints ----------


class ClipBotRunIn(BaseModel):
    source: str = Field(min_length=1, max_length=2048)
    min_seconds: int = Field(default=20, ge=5, le=300)
    max_seconds: int = Field(default=90, ge=5, le=300)
    max_clips: int = Field(default=5, ge=1, le=20)
    asr_provider: ASRProviderName = "auto"
    layout: LayoutMode = "auto"
    caption_style: CaptionStyleName = "pop"
    language: str | None = None
    hashtags: str = "#PodcastClips #Shorts"
    srt_path: str | None = None


class ReviewIn(BaseModel):
    decision: Literal["approved", "rejected", "draft"]
    title: str | None = None


class TrimIn(BaseModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    title: str | None = None
    layout: LayoutMode | None = None
    caption_style: CaptionStyleName | None = None


class HandoffIn(BaseModel):
    target: Literal["notion", "webhook"] = "webhook"
    webhook_url: str | None = None
    notion_database_id: str | None = None
    publish_mode: Literal["draft", "scheduled"] = "draft"


class WatchlistIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    source_type: Literal["youtube_channel", "podcast_rss", "playlist"] = "podcast_rss"
    feed_url: str = Field(min_length=3, max_length=2048)
    interval_minutes: int = Field(default=60, ge=5, le=1440)
    min_seconds: int = Field(default=20, ge=5, le=300)
    max_seconds: int = Field(default=90, ge=5, le=300)
    max_clips: int = Field(default=3, ge=1, le=10)
    asr_provider: ASRProviderName = "auto"
    layout: LayoutMode = "auto"
    caption_style: CaptionStyleName = "pop"


def _execute_clipbot_run(job_id: str, body: ClipBotRunIn) -> None:
    clipbot_jobs[job_id]["status"] = "running"
    try:
        pipeline = get_pipeline()
        drafts = pipeline.run(PipelineRunRequest(**body.model_dump()))
        clipbot_jobs[job_id].update(
            status="done",
            draft_ids=[d.id for d in drafts],
            count=len(drafts),
        )
    except Exception as exc:
        clipbot_jobs[job_id].update(status="failed", error=str(exc))


@app.post("/v1/clipbot/runs")
def start_clipbot_run(body: ClipBotRunIn, sync: Annotated[bool, Query()] = False) -> dict:
    if body.min_seconds > body.max_seconds:
        raise HTTPException(422, "min_seconds must be <= max_seconds")
    job_id = uuid.uuid4().hex
    clipbot_jobs[job_id] = {"status": "queued", "draft_ids": []}
    if sync:
        _execute_clipbot_run(job_id, body)
        if clipbot_jobs[job_id]["status"] == "failed":
            raise HTTPException(422, clipbot_jobs[job_id].get("error", "clipping run failed"))
        return {"job_id": job_id, **clipbot_jobs[job_id]}
    threading.Thread(target=_execute_clipbot_run, args=(job_id, body), daemon=True).start()
    return {"job_id": job_id, "status": "queued"}


@app.get("/v1/clipbot/runs/{job_id}")
def get_clipbot_run(job_id: str) -> dict:
    job = clipbot_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "clipbot run not found")
    return {"job_id": job_id, **job}


@app.get("/v1/clipbot/drafts")
def list_clipbot_drafts(
    status: Annotated[str | None, Query()] = None,
    run_id: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict:
    drafts = get_pipeline().store.list_drafts(status=status, run_id=run_id, limit=limit)
    return {"drafts": [d.as_dict() for d in drafts]}


@app.get("/v1/clipbot/drafts/{draft_id}")
def get_clipbot_draft(draft_id: str) -> dict:
    draft = get_pipeline().store.get_draft(draft_id)
    if not draft:
        raise HTTPException(404, "draft not found")
    return draft.as_dict()


@app.get("/v1/clipbot/drafts/{draft_id}/video")
def stream_draft_video(draft_id: str) -> FileResponse:
    draft = get_pipeline().store.get_draft(draft_id)
    if not draft or not Path(draft.mp4_path).is_file():
        raise HTTPException(404, "draft video not found")
    return FileResponse(draft.mp4_path, media_type="video/mp4", filename=f"clip_{draft.id}.mp4")


@app.get("/v1/clipbot/drafts/{draft_id}/srt")
def download_draft_srt(draft_id: str) -> FileResponse:
    draft = get_pipeline().store.get_draft(draft_id)
    if not draft or not Path(draft.srt_path).is_file():
        raise HTTPException(404, "draft srt not found")
    return FileResponse(draft.srt_path, media_type="application/x-subrip", filename=f"clip_{draft.id}.srt")


@app.post("/v1/clipbot/drafts/{draft_id}/review")
def review_draft(draft_id: str, body: ReviewIn) -> dict:
    try:
        updated = get_pipeline().review_draft(draft_id, body.decision, title=body.title)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return updated.as_dict()


@app.post("/v1/clipbot/drafts/{draft_id}/trim")
def trim_draft(draft_id: str, body: TrimIn) -> dict:
    try:
        updated = get_pipeline().trim_draft(
            draft_id,
            start_ms=body.start_ms,
            end_ms=body.end_ms,
            title=body.title,
            layout=body.layout,
            caption_style=body.caption_style,
        )
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return updated.as_dict()


@app.post("/v1/clipbot/drafts/{draft_id}/handoff")
def handoff_draft(draft_id: str, body: HandoffIn) -> dict:
    try:
        receipt = get_pipeline().handoff_draft(
            draft_id,
            target=body.target,
            webhook_url=body.webhook_url,
            notion_database_id=body.notion_database_id,
            publish_mode=body.publish_mode,
        )
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except HandoffError as exc:
        raise HTTPException(409, str(exc)) from exc
    return receipt.as_dict()


@app.get("/v1/clipbot/watchlists")
def list_watchlists() -> dict:
    return {"watchlists": [w.as_dict() for w in get_pipeline().store.list_watchlists()]}


@app.post("/v1/clipbot/watchlists")
def create_watchlist(body: WatchlistIn) -> dict:
    wl = WatchlistRecord(id=uuid.uuid4().hex[:12], **body.model_dump())
    return get_pipeline().store.save_watchlist(wl).as_dict()


@app.post("/v1/clipbot/watchlists/{watchlist_id}/poll")
def poll_watchlist(watchlist_id: str) -> dict:
    try:
        drafts = get_pipeline().poll_watchlist(watchlist_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"created": len(drafts), "draft_ids": [d.id for d in drafts]}


@app.delete("/v1/clipbot/watchlists/{watchlist_id}")
def delete_watchlist(watchlist_id: str) -> dict:
    if not get_pipeline().store.delete_watchlist(watchlist_id):
        raise HTTPException(404, "watchlist not found")
    return {"deleted": watchlist_id}
