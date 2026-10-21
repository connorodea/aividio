"""Dependency-free local video job API; FFmpeg renders a placeholder composition."""
import json
import os
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(os.getenv('DATA_DIR', '/data'))
ROOT.mkdir(parents=True, exist_ok=True)
JOBS = ROOT / 'jobs'
JOBS.mkdir(exist_ok=True)
LOCK = threading.Lock()

def save(job):
    with LOCK:
        tmp = JOBS / (job['id'] + '.tmp')
        tmp.write_text(json.dumps(job, indent=2))
        tmp.replace(JOBS / (job['id'] + '.json'))

def load(job_id):
    path = JOBS / (job_id + '.json')
    return json.loads(path.read_text()) if path.exists() else None

def render(job):
    try:
        job['status'] = 'rendering'; save(job)
        output = ROOT / (job['id'] + '.mp4')
        # Explicitly a smoke-test render; real generation will use a separate adapter.
        cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
               '-f', 'lavfi', '-i', 'color=c=0x14213d:s=540x960:r=24',
               '-f', 'lavfi', '-i', 'anullsrc=r=44100:cl=stereo',
               '-t', '3', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
               '-c:a', 'aac', '-shortest', str(output)]
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
        job['status'] = 'completed'; job['output'] = str(output)
    except Exception as exc:
        job['status'] = 'failed'; job['error'] = str(exc)
    save(job)

class Handler(BaseHTTPRequestHandler):
    def send_json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        if self.path == '/health':
            return self.send_json(200, {'status': 'ok'})
        if self.path.startswith('/jobs/'):
            job_id = self.path.removeprefix('/jobs/')
            if not job_id or any(c not in '0123456789abcdef-' for c in job_id):
                return self.send_json(400, {'error': 'invalid job id'})
            job = load(job_id)
            return self.send_json(200, job) if job else self.send_json(404, {'error': 'not found'})
        return self.send_json(404, {'error': 'not found'})

    def do_POST(self):
        if self.path != '/jobs':
            return self.send_json(404, {'error': 'not found'})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if size < 1 or size > 8192:
                raise ValueError('request must be 1–8192 bytes')
            payload = json.loads(self.rfile.read(size))
            topic = payload.get('topic')
            if not isinstance(topic, str) or not 1 <= len(topic.strip()) <= 500:
                raise ValueError('topic must be 1–500 characters')
        except (ValueError, json.JSONDecodeError) as exc:
            return self.send_json(400, {'error': str(exc)})
        job = {'id': str(uuid.uuid4()), 'topic': topic.strip(), 'status': 'queued',
               'created_at': datetime.now(timezone.utc).isoformat(), 'mode': 'smoke_test'}
        save(job)
        threading.Thread(target=render, args=(job,), daemon=True).start()
        return self.send_json(202, job)

if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', int(os.getenv('PORT', '8080'))), Handler).serve_forever()
