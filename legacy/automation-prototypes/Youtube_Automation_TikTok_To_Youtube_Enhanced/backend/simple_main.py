from fastapi import FastAPI, BackgroundTasks, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
import uvicorn
import asyncio
import json
import uuid
from typing import Dict, List
import os
import subprocess
import sys
from datetime import datetime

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

class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        self.active_connections.remove(websocket)

    async def broadcast(self, message: str):
        for connection in self.active_connections:
            try:
                await connection.send_text(message)
            except:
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
        jobs[job_id]["status"] = "running"
        
        # Change to project root directory
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        
        # Stage 1: Update song in automation script
        await update_job_progress(job_id, "Preparing automation", 10, f"Setting up for song: {song_name}")
        
        # Run the original automation script
        await update_job_progress(job_id, "Running automation pipeline", 20, "Starting TikTok video compilation process")
        
        # Execute the original Python script
        try:
            result = subprocess.run([
                sys.executable, 
                os.path.join(project_root, "run_all_programs_build_compilation.py")
            ], cwd=project_root, capture_output=True, text=True, timeout=600)
            
            if result.returncode == 0:
                await update_job_progress(job_id, "Compilation complete", 100, "Automation pipeline completed successfully")
                jobs[job_id].update({
                    "status": "completed",
                    "progress": 100,
                    "stage": "Completed",
                    "message": "Automation pipeline completed successfully",
                    "completed_at": datetime.now()
                })
            else:
                await update_job_progress(job_id, "Error", 100, f"Pipeline failed: {result.stderr}")
                jobs[job_id].update({
                    "status": "failed",
                    "stage": "Error",
                    "message": f"Pipeline failed: {result.stderr}",
                    "error": result.stderr,
                    "completed_at": datetime.now()
                })
        except subprocess.TimeoutExpired:
            await update_job_progress(job_id, "Error", 100, "Pipeline timed out after 10 minutes")
            jobs[job_id].update({
                "status": "failed",
                "stage": "Error",
                "message": "Pipeline timed out after 10 minutes",
                "error": "Timeout",
                "completed_at": datetime.now()
            })
        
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
    except WebSocketDisconnect:
        manager.disconnect(websocket)

@app.post("/api/jobs", response_model=dict)
async def create_job(job_request: JobRequest, background_tasks: BackgroundTasks):
    """Create a new automation job"""
    job_id = str(uuid.uuid4())
    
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
    song_directory = '../songs_directory/'
    try:
        with open(song_directory + 'songs_used.txt', 'r', encoding='utf-8', errors='ignore') as f:
            used_songs = [song.strip() for song in f.read().split('\n') if song.strip()]
        return {"used_songs": used_songs}
    except FileNotFoundError:
        return {"used_songs": []}

@app.get("/api/songs/available")
async def get_available_songs():
    """Get list of available songs"""
    song_directory = '../songs_directory/'
    try:
        with open(song_directory + 'songs.txt', 'r', encoding='utf-8', errors='ignore') as f:
            all_songs = [song.strip() for song in f.read().split('\n') if song.strip()]
        return {"available_songs": all_songs}
    except FileNotFoundError:
        return {"available_songs": []}

@app.get("/api/videos/{song_name}")
async def list_videos(song_name: str):
    """List generated videos for a song"""
    video_path = f"../videos/{song_name}"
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

# React frontend
@app.get("/react", response_class=HTMLResponse)
async def react_frontend():
    try:
        with open("../react_frontend.html", "r") as f:
            return f.read()
    except FileNotFoundError:
        return HTMLResponse("React frontend not found", status_code=404)

# Simple HTML interface
@app.get("/", response_class=HTMLResponse)
async def root():
    return """
    <!DOCTYPE html>
    <html>
    <head>
        <title>YouTube Automation Dashboard</title>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>
            body { font-family: Arial, sans-serif; margin: 40px; background: #f5f5f5; }
            .container { max-width: 800px; margin: 0 auto; background: white; padding: 20px; border-radius: 8px; box-shadow: 0 2px 10px rgba(0,0,0,0.1); }
            h1 { color: #333; margin-bottom: 30px; }
            .form-group { margin-bottom: 20px; }
            label { display: block; margin-bottom: 5px; font-weight: bold; }
            input, button { padding: 10px; font-size: 16px; border: 1px solid #ddd; border-radius: 4px; }
            input { width: 100%; box-sizing: border-box; }
            button { background: #007bff; color: white; border: none; cursor: pointer; }
            button:hover { background: #0056b3; }
            .job { border: 1px solid #ddd; padding: 15px; margin: 10px 0; border-radius: 4px; background: #f9f9f9; }
            .progress { width: 100%; height: 20px; background: #e0e0e0; border-radius: 4px; overflow: hidden; }
            .progress-bar { height: 100%; background: #007bff; transition: width 0.3s; }
            .status { font-weight: bold; margin-bottom: 10px; }
            .status.completed { color: green; }
            .status.failed { color: red; }
            .status.running { color: blue; }
            .connection-status { margin-bottom: 20px; padding: 10px; border-radius: 4px; }
            .connected { background: #d4edda; color: #155724; }
            .disconnected { background: #f8d7da; color: #721c24; }
        </style>
    </head>
    <body>
        <div class="container">
            <h1>🎬 YouTube Automation Dashboard</h1>
            
            <div id="connection-status" class="connection-status disconnected">
                ⚠️ Connecting to server...
            </div>
            
            <div class="form-group">
                <label for="songName">Song Name:</label>
                <input type="text" id="songName" placeholder="Enter song name...">
            </div>
            
            <button onclick="createJob()">🚀 Create Compilation Job</button>
            
            <h2>Jobs</h2>
            <div id="jobs"></div>
        </div>

        <script>
            let ws;
            let jobs = {};
            
            function connectWebSocket() {
                ws = new WebSocket('ws://localhost:8001/ws');
                
                ws.onopen = function() {
                    document.getElementById('connection-status').className = 'connection-status connected';
                    document.getElementById('connection-status').innerHTML = '✅ Connected to server';
                };
                
                ws.onmessage = function(event) {
                    const message = JSON.parse(event.data);
                    if (message.job_id && jobs[message.job_id]) {
                        updateJobDisplay(message.job_id, message);
                    }
                };
                
                ws.onclose = function() {
                    document.getElementById('connection-status').className = 'connection-status disconnected';
                    document.getElementById('connection-status').innerHTML = '❌ Disconnected from server';
                    setTimeout(connectWebSocket, 3000);
                };
            }
            
            async function createJob() {
                const songName = document.getElementById('songName').value.trim();
                if (!songName) {
                    alert('Please enter a song name');
                    return;
                }
                
                try {
                    const response = await fetch('/api/jobs', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ song_name: songName })
                    });
                    
                    const result = await response.json();
                    document.getElementById('songName').value = '';
                    loadJobs();
                } catch (error) {
                    alert('Failed to create job: ' + error.message);
                }
            }
            
            async function loadJobs() {
                try {
                    const response = await fetch('/api/jobs');
                    const data = await response.json();
                    
                    jobs = {};
                    data.jobs.forEach(job => jobs[job.job_id] = job);
                    
                    displayJobs(data.jobs);
                } catch (error) {
                    console.error('Failed to load jobs:', error);
                }
            }
            
            function displayJobs(jobList) {
                const container = document.getElementById('jobs');
                if (jobList.length === 0) {
                    container.innerHTML = '<p>No jobs yet. Create your first compilation!</p>';
                    return;
                }
                
                container.innerHTML = jobList.map(job => `
                    <div class="job">
                        <div class="status ${job.status}">${job.song_name} - ${job.status.toUpperCase()}</div>
                        <div>${job.stage}: ${job.message}</div>
                        <div class="progress">
                            <div class="progress-bar" style="width: ${job.progress}%"></div>
                        </div>
                        <small>Created: ${new Date(job.created_at).toLocaleString()}</small>
                        ${job.status === 'completed' ? '<br><button onclick="viewVideos(\'' + job.song_name + '\')">View Videos</button>' : ''}
                    </div>
                `).join('');
            }
            
            function updateJobDisplay(jobId, update) {
                if (jobs[jobId]) {
                    jobs[jobId].stage = update.stage || jobs[jobId].stage;
                    jobs[jobId].progress = update.progress !== undefined ? update.progress : jobs[jobId].progress;
                    jobs[jobId].message = update.message || jobs[jobId].message;
                    
                    displayJobs(Object.values(jobs));
                }
            }
            
            async function viewVideos(songName) {
                try {
                    const response = await fetch(`/api/videos/${encodeURIComponent(songName)}`);
                    const data = await response.json();
                    
                    if (data.videos.length === 0) {
                        alert('No videos found for this song');
                        return;
                    }
                    
                    const videoList = data.videos.map(video => 
                        `<a href="http://localhost:8001${video.path}" target="_blank">${video.filename}</a>`
                    ).join('<br>');
                    
                    const popup = window.open('', '_blank', 'width=600,height=400');
                    popup.document.write(`
                        <html>
                            <head><title>Videos for ${songName}</title></head>
                            <body style="font-family: Arial, sans-serif; padding: 20px;">
                                <h1>Videos for "${songName}"</h1>
                                ${videoList}
                            </body>
                        </html>
                    `);
                } catch (error) {
                    alert('Failed to load videos: ' + error.message);
                }
            }
            
            // Initialize
            connectWebSocket();
            loadJobs();
            setInterval(loadJobs, 10000); // Refresh every 10 seconds
        </script>
    </body>
    </html>
    """

# Mount static files for serving videos and thumbnails
if os.path.exists("../videos"):
    app.mount("/videos", StaticFiles(directory="../videos"), name="videos")
if os.path.exists("../thumbnails"):
    app.mount("/thumbnails", StaticFiles(directory="../thumbnails"), name="thumbnails")

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8001, reload=True)