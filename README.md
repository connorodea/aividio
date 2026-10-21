# Video Studio — Self-Hosted Short-Form Video Generation SaaS

**Status**: MVP in development (P0–P2 phases)  
**Goal**: Commercial-grade, self-hostable Revid.ai alternative  
**Vertical Slice**: Topic → Script → Footage → Voiceover → Captions → MP4 + SRT

## Architecture

- **Frontend**: Next.js (TBD, P3)
- **API**: FastAPI + PostgreSQL
- **Queue**: Celery + Redis
- **Rendering**: FFmpeg
- **Speech**: Claude API (scripts) + Piper TTS (voiceover)
- **Transcription**: faster-whisper (captions)

## Quick Start

### Prerequisites

- Docker & Docker Compose
- Python 3.13+
- Anthropic API key (for script generation)

### Local Development

```bash
# Copy environment variables
cp .env.example .env

# Start infrastructure (Postgres, Redis)
docker compose up -d postgres redis

# Install dependencies
pip install -r requirements.txt

# Run migrations (create schema)
python -c "from src.video_studio.database import init_db; init_db()"

# Start API
python -m uvicorn src.video_studio.main:app --reload

# In another terminal: start Celery worker
celery -A src.video_studio.tasks celery_app worker --loglevel=info

# Test health endpoint
curl http://localhost:8080/health
```

### API Usage

**Create a job**:
```bash
curl -X POST http://localhost:8080/jobs \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"topic":"How AI changes video production"}'
```

**Check job status**:
```bash
curl http://localhost:8080/jobs/JOB_ID \
  -H "Authorization: Bearer YOUR_API_KEY"
```

**List jobs**:
```bash
curl http://localhost:8080/jobs \
  -H "Authorization: Bearer YOUR_API_KEY"
```

**Cancel a job**:
```bash
curl -X POST http://localhost:8080/jobs/JOB_ID/cancel \
  -H "Authorization: Bearer YOUR_API_KEY"
```

### Running in Docker Compose

```bash
# Build and start all services
docker compose up --build

# View logs
docker compose logs -f api

# Run tests
docker compose exec api pytest
```

## Project Structure

```
src/video_studio/
  ├── main.py           # FastAPI application
  ├── database.py       # SQLAlchemy models, session management
  ├── schema.py         # Pydantic models (Job, Timeline, Scene types)
  ├── tasks.py          # Celery task definitions
  ├── renderer.py       # FFmpeg rendering and caption generation
  └── generators/
      ├── script.py     # Claude-based script generation
      └── voiceover.py  # Piper TTS voiceover generation

tests/
  ├── test_schema.py    # Unit tests for data models
  └── test_api.py       # Integration tests for API endpoints

docs/
  ├── ARCHITECTURE.md   # System design, timeline schema, security boundaries
  └── P0_LICENSE_AUDIT.md # Licensing findings and vendor decisions
```

## Development Phases

- **P0**: ✅ Discovery & licenses (schema, arch, audit)
- **P1**: 🔄 Platform & data (API, DB, queue, auth)
- **P2**: ⏳ Video generation (script → render pipeline)
- **P3**: ⏳ Frontend & editor (Next.js dashboard)
- **P4**: ⏳ SaaS & security (metering, billing, multi-tenant)
- **P5**: ⏳ Distribution & analytics (publishing, metrics)

## Testing

```bash
# Unit tests
pytest tests/

# Integration tests (requires running services)
docker compose up -d postgres redis
pytest tests/test_api.py -v

# Coverage report
pytest --cov=src/video_studio tests/
```

## Environment Variables

- `DATABASE_URL`: PostgreSQL connection string
- `REDIS_URL`: Redis connection string
- `ANTHROPIC_API_KEY`: Claude API key for script generation
- `PORT`: API port (default: 8080)

## Security

- **API Key Authentication**: All endpoints require `Authorization: Bearer <api-key>`
- **Tenant Isolation**: All queries filter by `tenant_id`
- **No Secrets in Git**: Use environment variables only
- **Signed Output URLs**: S3-compatible storage with short-lived signed URLs (TBD)

## Known Limitations

- **MVP Scope**: No UI, no billing, no advanced editing
- **Voiceover**: Currently uses espeak-ng; Piper TTS setup deferred
- **Captions**: Extracted from faster-whisper; no style customization yet
- **Stock Footage**: Search not yet implemented; use placeholder clips in MVP
- **Publishing**: No direct platform integrations yet

## Next Steps

1. P2: Complete video generation pipeline (script → render)
2. P3: Next.js UI with job creation and status dashboard
3. P4: Multi-tenant auth, usage metering, billing integrations
4. P5: TikTok/Insta/YouTube publishing, analytics dashboard
