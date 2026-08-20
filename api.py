"""HTTP API for clip-machine.

Job-based: POST /clips queues a render, GET /clips/{id} polls status,
GET /clips/{id}/download fetches the finished mp4 once done.
"""
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from clipmaker import build_video, download_clip

OUTPUT_DIR = Path(__file__).parent / "outputs"
OUTPUT_DIR.mkdir(exist_ok=True)

app = FastAPI(title="clip-machine API")
jobs = {}


class ClipRequest(BaseModel):
    url: str
    start: str
    end: str
    hashtags: str
    quote: str
    highlight: Optional[str] = None


def _run_job(job_id: str, req: ClipRequest):
    jobs[job_id]["status"] = "running"
    try:
        output = OUTPUT_DIR / f"{job_id}.mp4"
        with tempfile.TemporaryDirectory() as td:
            trimmed = Path(td) / "trimmed.mp4"
            download_clip(req.url, req.start, req.end, trimmed)
            build_video(trimmed, req.hashtags, req.quote, req.highlight, output)
        jobs[job_id].update(status="done", output=str(output))
    except Exception as e:
        jobs[job_id].update(status="failed", error=str(e))


@app.post("/clips")
def create_clip(req: ClipRequest):
    job_id = uuid.uuid4().hex
    jobs[job_id] = {"status": "queued"}
    threading.Thread(target=_run_job, args=(job_id, req), daemon=True).start()
    return {"job_id": job_id, "status": "queued"}


@app.get("/clips/{job_id}")
def get_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return {"job_id": job_id, **{k: v for k, v in job.items() if k != "output"}}


@app.get("/clips/{job_id}/download")
def download(job_id: str):
    job = jobs.get(job_id)
    if not job or job.get("status") != "done":
        raise HTTPException(404, "not ready")
    return FileResponse(job["output"], media_type="video/mp4", filename=f"{job_id}.mp4")


@app.get("/healthz")
def health():
    return {"ok": True}
