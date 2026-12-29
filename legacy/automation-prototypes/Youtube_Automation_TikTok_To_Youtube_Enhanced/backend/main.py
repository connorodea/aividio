from fastapi import FastAPI, BackgroundTasks, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn
import asyncio
import json
import uuid
from typing import Dict, List
import os
import sys
from datetime import datetime

# Add parent directory to path to import existing modules
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from get_videos_from_tiktok import FetchVideos
from join_videos_together import CreateCompilation
from make_thumbnails import BuildThumbnail

app = FastAPI(title="YouTube Automation API", version="1.0.0")

# Enable CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Global job storage and WebSocket connections
jobs: Dict[str, dict] = {}
active_connections: List[WebSocket] = []

class JobRequest(BaseModel):
    song_name: str
    settings: dict = {}

class JobStatus(BaseModel):
    job_id: str
    status: str
    progress: int
    stage: str
    message: str
    created_at: datetime
    completed_at: datetime = None
    error: str = None

class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        self.active_connections.remove(websocket)

    async def send_personal_message(self, message: str, websocket: WebSocket):
        await websocket.send_text(message)

    async def broadcast(self, message: str):
        for connection in self.active_connections:
            try:
                await connection.send_text(message)
            except:
                # Connection is dead, remove it
                self.active_connections.remove(connection)

manager = ConnectionManager()

async def update_job_progress(job_id: str, stage: str, progress: int, message: str = ""):
    """Update job progress and broadcast to connected clients"""
    if job_id in jobs:
        jobs[job_id].update({
            "stage": stage,
            "progress": progress,
            "message": message,
            "last_updated": datetime.now()
        })
        
        # Broadcast update to all connected clients
        update_message = json.dumps({
            "type": "job_update",
            "job_id": job_id,
            "stage": stage,
            "progress": progress,
            "message": message
        })
        await manager.broadcast(update_message)

async def run_automation_pipeline(job_id: str, song_name: str):
    """Run the complete automation pipeline with progress updates"""
    try:
        # Initialize classes
        fv = FetchVideos()
        cc = CreateCompilation()
        bt = BuildThumbnail()
        
        jobs[job_id]["status"] = "running"
        
        # Stage 1: Fetch Videos
        await update_job_progress(job_id, "Fetching TikTok videos", 10, f"Searching for videos with song: {song_name}")
        fv.run(song_name)
        await update_job_progress(job_id, "Fetching TikTok videos", 30, "Videos downloaded successfully")
        
        # Stage 2: Create Compilation
        await update_job_progress(job_id, "Creating compilation", 40, "Joining videos together")
        try:
            cc.run(song_name)
            await update_job_progress(job_id, "Creating compilation", 70, "Compilation created successfully")
        except Exception as e:
            await update_job_progress(job_id, "Creating compilation", 70, f"Warning: {str(e)}")
        
        # Stage 3: Build Thumbnail
        await update_job_progress(job_id, "Building thumbnail", 80, "Generating thumbnail")
        try:
            bt.run(song_name)
            await update_job_progress(job_id, "Building thumbnail", 90, "Thumbnail created successfully")
        except Exception as e:
            await update_job_progress(job_id, "Building thumbnail", 90, f"Warning: {str(e)}")
        
        # Complete
        jobs[job_id].update({
            "status": "completed",
            "progress": 100,
            "stage": "Completed",
            "message": "Automation pipeline completed successfully",
            "completed_at": datetime.now()
        })
        
        completion_message = json.dumps({
            "type": "job_complete",
            "job_id": job_id,
            "message": "Automation pipeline completed successfully"
        })
        await manager.broadcast(completion_message)
        
    except Exception as e:
        jobs[job_id].update({
            "status": "failed",
            "stage": "Error",
            "message": f"Pipeline failed: {str(e)}",
            "error": str(e),
            "completed_at": datetime.now()
        })
        
        error_message = json.dumps({
            "type": "job_error",
            "job_id": job_id,
            "error": str(e)
        })
        await manager.broadcast(error_message)

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            # Echo back or handle client messages if needed
            await manager.send_personal_message(f"Message received: {data}", websocket)
    except WebSocketDisconnect:
        manager.disconnect(websocket)

@app.post("/api/jobs", response_model=dict)
async def create_job(job_request: JobRequest, background_tasks: BackgroundTasks):
    """Create a new automation job"""
    job_id = str(uuid.uuid4())
    
    # Initialize job
    jobs[job_id] = {
        "job_id": job_id,
        "song_name": job_request.song_name,
        "status": "queued",
        "progress": 0,
        "stage": "Queued",
        "message": "Job queued for processing",
        "created_at": datetime.now(),
        "settings": job_request.settings
    }
    
    # Add to background tasks
    background_tasks.add_task(run_automation_pipeline, job_id, job_request.song_name)
    
    return {"job_id": job_id, "message": "Job created successfully"}

@app.get("/api/jobs/{job_id}")
async def get_job_status(job_id: str):
    """Get status of a specific job"""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    
    return jobs[job_id]

@app.get("/api/jobs")
async def list_jobs():
    """List all jobs"""
    return {"jobs": list(jobs.values())}

@app.delete("/api/jobs/{job_id}")
async def cancel_job(job_id: str):
    """Cancel a job (mark as cancelled)"""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    
    jobs[job_id].update({
        "status": "cancelled",
        "stage": "Cancelled",
        "message": "Job cancelled by user",
        "completed_at": datetime.now()
    })
    
    return {"message": "Job cancelled successfully"}

@app.get("/api/songs/used")
async def get_used_songs():
    """Get list of songs that have been used"""
    song_directory = './songs_directory/'
    try:
        with open(song_directory + 'songs_used.txt', 'r') as f:
            used_songs = [song.strip() for song in f.read().split('\n') if song.strip()]
        return {"used_songs": used_songs}
    except FileNotFoundError:
        return {"used_songs": []}

@app.get("/api/songs/available")
async def get_available_songs():
    """Get list of available songs"""
    song_directory = './songs_directory/'
    try:
        with open(song_directory + 'songs.txt', 'r') as f:
            all_songs = [song.strip() for song in f.read().split('\n') if song.strip()]
        return {"available_songs": all_songs}
    except FileNotFoundError:
        return {"available_songs": []}

@app.get("/api/videos/{song_name}")
async def list_videos(song_name: str):
    """List generated videos for a song"""
    video_path = f"./videos/{song_name}"
    if not os.path.exists(video_path):
        return {"videos": []}
    
    videos = []
    for filename in os.listdir(video_path):
        if filename.endswith('.mp4'):
            videos.append({
                "filename": filename,
                "path": f"/videos/{song_name}/{filename}",
                "size": os.path.getsize(os.path.join(video_path, filename))
            })
    
    return {"videos": videos}

@app.get("/")
async def root():
    return {"message": "YouTube Automation API", "version": "1.0.0"}

# Mount static files for serving videos and thumbnails
if os.path.exists("./videos"):
    app.mount("/videos", StaticFiles(directory="./videos"), name="videos")
if os.path.exists("./thumbnails"):
    app.mount("/thumbnails", StaticFiles(directory="./thumbnails"), name="thumbnails")

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8001, reload=True)