"""FastAPI application for Video Studio."""

from fastapi import FastAPI, Depends, HTTPException, Header
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import desc
from uuid import UUID
import os

from .database import init_db, get_db, Job, Tenant, JobStatus
from .schema import JobCreate, Job as JobSchema

app = FastAPI(title="Video Studio API", version="0.1.0")


@app.on_event("startup")
def startup():
    init_db()


def verify_api_key(authorization: str = Header(None), db: Session = Depends(get_db)) -> UUID:
    """Extract and verify API key from Authorization header."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid authorization")

    api_key = authorization.replace("Bearer ", "", 1)
    tenant = db.query(Tenant).filter(Tenant.api_key == api_key).first()

    if not tenant:
        raise HTTPException(status_code=401, detail="Invalid API key")

    return tenant.id


@app.get("/health")
def health():
    """Health check endpoint."""
    return {"status": "ok", "version": "0.1.0"}


@app.post("/jobs", response_model=dict)
def create_job(req: JobCreate, tenant_id: UUID = Depends(verify_api_key), db: Session = Depends(get_db)):
    """Create a new video generation job."""
    job = Job(
        tenant_id=tenant_id,
        topic=req.topic.strip(),
        aspect_ratio=req.aspect_ratio,
        status=JobStatus.QUEUED,
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    # TODO: Enqueue to Celery

    return {
        "id": str(job.id),
        "tenant_id": str(job.tenant_id),
        "topic": job.topic,
        "status": job.status.value,
        "created_at": job.created_at.isoformat(),
    }


@app.get("/jobs/{job_id}")
def get_job(job_id: UUID, tenant_id: UUID = Depends(verify_api_key), db: Session = Depends(get_db)):
    """Get job status and details."""
    job = db.query(Job).filter(
        Job.id == job_id,
        Job.tenant_id == tenant_id,
    ).first()

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    return {
        "id": str(job.id),
        "tenant_id": str(job.tenant_id),
        "topic": job.topic,
        "status": job.status.value,
        "output_url": job.output_url,
        "error": job.error,
        "created_at": job.created_at.isoformat(),
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


@app.get("/jobs")
def list_jobs(
    limit: int = 50,
    offset: int = 0,
    tenant_id: UUID = Depends(verify_api_key),
    db: Session = Depends(get_db),
):
    """List jobs for authenticated tenant."""
    jobs = (
        db.query(Job)
        .filter(Job.tenant_id == tenant_id)
        .order_by(desc(Job.created_at))
        .limit(limit)
        .offset(offset)
        .all()
    )

    return {
        "jobs": [
            {
                "id": str(j.id),
                "topic": j.topic,
                "status": j.status.value,
                "created_at": j.created_at.isoformat(),
            }
            for j in jobs
        ],
        "limit": limit,
        "offset": offset,
    }


@app.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: UUID,
    tenant_id: UUID = Depends(verify_api_key),
    db: Session = Depends(get_db),
):
    """Cancel a queued or in-progress job."""
    job = db.query(Job).filter(
        Job.id == job_id,
        Job.tenant_id == tenant_id,
    ).first()

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
        raise HTTPException(status_code=400, detail=f"Cannot cancel job with status {job.status.value}")

    job.status = JobStatus.CANCELLED
    db.commit()

    return {"id": str(job.id), "status": "cancelled"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
