"""Main FastAPI application with dashboard and scheduler."""
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pipeline import VideoPipeline
from scheduler import PipelineScheduler
from modules.database import Database
from utils.config_loader import load_config, get_all_channel_names
import uvicorn
from contextlib import asynccontextmanager


# Global scheduler instance
scheduler = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager for startup and shutdown events."""
    global scheduler
    
    # Startup
    print("\n" + "="*60)
    print("Starting AI YouTube Pipeline Dashboard")
    print("="*60 + "\n")
    
    # Initialize and start scheduler
    scheduler = PipelineScheduler()
    scheduler.schedule_all_channels()
    scheduler.start()
    
    print("\n[Dashboard] Server ready at http://localhost:8000")
    print("[Dashboard] Press Ctrl+C to stop\n")
    
    yield
    
    # Shutdown
    if scheduler:
        scheduler.stop()
    print("\n[Dashboard] Server stopped")


# Initialize FastAPI app
app = FastAPI(
    title="AI YouTube Pipeline",
    description="Multi-channel AI YouTube automation system",
    lifespan=lifespan
)

# Setup templates
templates = Jinja2Templates(directory="templates")

# Load configuration
config = load_config()
database = Database(config['database']['path'])
pipeline = VideoPipeline()


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Main dashboard page."""
    channels = get_all_channel_names(config)
    uploads = database.get_all_uploads(limit=50)
    channel_stats = database.get_all_channel_stats()
    
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "channels": channels,
            "uploads": uploads,
            "channel_stats": channel_stats
        }
    )


@app.post("/run")
async def run_channel(channel: str = Form(...)):
    """Run pipeline for a specific channel."""
    print(f"\n[Dashboard] Manual trigger for channel: {channel}")
    
    try:
        result = pipeline.run_for_channel(channel)
        
        if result['success']:
            print(f"[Dashboard] Successfully generated video for {channel}")
        else:
            print(f"[Dashboard] Failed to generate video for {channel}: {result.get('error')}")
    
    except Exception as e:
        print(f"[Dashboard] Error running pipeline: {e}")
    
    return RedirectResponse(url="/", status_code=303)


@app.post("/run_all")
async def run_all_channels():
    """Run pipeline for all channels."""
    print("\n[Dashboard] Manual trigger for ALL channels")
    
    try:
        results = pipeline.run_all_channels()
        
        success_count = sum(1 for r in results.values() if r['success'])
        total_count = len(results)
        
        print(f"[Dashboard] Completed {success_count}/{total_count} channels successfully")
    
    except Exception as e:
        print(f"[Dashboard] Error running pipelines: {e}")
    
    return RedirectResponse(url="/", status_code=303)


@app.get("/api/channels")
async def get_channels():
    """API endpoint to get all channels."""
    return {"channels": get_all_channel_names(config)}


@app.get("/api/uploads")
async def get_uploads(limit: int = 50):
    """API endpoint to get recent uploads."""
    uploads = database.get_all_uploads(limit=limit)
    
    return {
        "uploads": [
            {
                "id": u[0],
                "channel": u[1],
                "title": u[2],
                "video_id": u[3],
                "timestamp": u[4]
            }
            for u in uploads
        ]
    }


@app.get("/api/stats")
async def get_stats():
    """API endpoint to get channel statistics."""
    return {"stats": database.get_all_channel_stats()}


@app.get("/api/scheduler/jobs")
async def get_scheduled_jobs():
    """API endpoint to get scheduled jobs."""
    global scheduler
    
    if not scheduler:
        return {"jobs": []}
    
    jobs = scheduler.get_jobs()
    
    return {
        "jobs": [
            {
                "id": job.id,
                "name": job.name,
                "next_run": str(job.next_run_time) if job.next_run_time else None
            }
            for job in jobs
        ]
    }


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=False
    )
