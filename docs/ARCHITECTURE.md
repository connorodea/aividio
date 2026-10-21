# Video Studio Architecture

**Version**: 1.0  
**Status**: Specification  
**Date**: 2026-10-21

## Principles

1. **API-first, modular** — Clear interfaces between orchestration, rendering, inference, storage
2. **Provider-agnostic** — Pluggable LLM, TTS, ASR, image/video models
3. **Deterministic rendering** — Canonical timeline schema (JSON) → FFmpeg composition
4. **Durable jobs** — Resumable, idempotent, with explicit retry/cancellation
5. **Tenant isolation** — Multi-tenant data access enforced at storage and query layers
6. **No hardcoded secrets** — All credentials via environment, rotated keys, signed URLs

## System Layers

```
┌─────────────────────────────────┐
│     Next.js UI & API Router     │  (Dashboard, auth, webhooks)
├─────────────────────────────────┤
│    FastAPI Orchestration Layer   │  (Job lifecycle, timeline spec)
├─────────────────────────────────┤
│   Modular Plugin Adapters        │
│  - Script generation (LLM)       │
│  - TTS / ASR (Piper, faster-w.)  │
│  - Image/video search & fetch    │
│  - Caption layout / timing       │
└─────────────────────────────────┘
       ↓↓↓ (Durable Job Queue)
┌─────────────────────────────────┐
│   Celery + Redis (Job Executor)  │  (Work distribution, retries)
├─────────────────────────────────┤
│   FFmpeg Renderer (Worker)       │  (Timeline JSON → MP4 + SRT)
├─────────────────────────────────┤
│   PostgreSQL (Job metadata)      │  (Execution logs, billing)
├─────────────────────────────────┤
│   S3-compatible (Media storage)  │  (Input, output, signed URLs)
└─────────────────────────────────┘
```

## Canonical Timeline Schema

**Purpose**: Deterministic source of truth for video rendering.

```json
{
  "id": "uuid",
  "tenant_id": "uuid",
  "version": "1.0",
  "duration_ms": 180000,
  "resolution": { "width": 1080, "height": 1920 },
  "framerate": 30,
  "audio_sample_rate": 44100,
  "scenes": [
    {
      "start_ms": 0,
      "duration_ms": 60000,
      "type": "title_card",
      "text": "How AI Changes Everything",
      "background_color": "#14213d",
      "font": "sans-serif",
      "font_size": 48
    },
    {
      "start_ms": 60000,
      "duration_ms": 90000,
      "type": "video_clip",
      "asset_id": "uuid",
      "position": { "x": 0, "y": 0, "width": 1080, "height": 1920 },
      "volume": 0.8
    },
    {
      "start_ms": 0,
      "duration_ms": 180000,
      "type": "audio_track",
      "asset_id": "voiceover-audio-uuid",
      "volume": 1.0
    },
    {
      "start_ms": 120000,
      "duration_ms": 3000,
      "type": "caption",
      "text": "Artificial intelligence is reshaping industries.",
      "position": { "x": 0, "y": 1700, "width": 1080, "height": 220 },
      "font_size": 32,
      "text_color": "#ffffff",
      "background_color": "#000000aa",
      "alignment": "center"
    }
  ]
}
```

## Job Lifecycle

```
Create → Queue → (Retry policy) → Render → Publish → Done
                     ↓
                  Failed
```

1. **Create**: Topic + config → script generation request
2. **Queue**: Job persisted to PostgreSQL, placed in Celery queue
3. **Render**: Worker fetches timeline, renders video via FFmpeg
4. **Publish**: Output signed to S3, webhook posted
5. **Done**: Cleanup, billing recorded
6. **Failed**: Retry with backoff, eventually dead-letter

## Vertical Slice: MVP (P2 complete)

**Input**: Topic (text)  
**Output**: 1080×1920 MP4 + SRT captions (3–5 min)

**Pipeline**:
1. Generate script from topic (LLM)
2. Select stock footage by keyword (search index or API)
3. Generate voiceover (Piper TTS)
4. Transcribe + align captions (faster-whisper)
5. Build timeline JSON (composition)
6. Render MP4 (FFmpeg) + extract SRT

**Not in MVP**: Next.js UI, auth, metering, publishing integrations, batch operations.

## Security Boundaries

- **Tenant isolation**: All queries filter `WHERE tenant_id = :tenant_id`
- **Asset access**: Signed URLs with short TTL (15 min)
- **Job ownership**: Only tenant who created job can view/cancel
- **Secrets**: Env vars only, rotated per deployment
- **Media sanitization**: Verify MP4 headers, SRT encoding before serving
