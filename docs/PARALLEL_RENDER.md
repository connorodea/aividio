# Deterministic Parallel Frame-Range Chunk Rendering

AIVIDIO eliminates the single-Chromium sequential frame-capture bottleneck by partitioning graphic and composition renders into contiguous integer frame-range chunks rendered in parallel and stitched losslessly with FFmpeg `concat`.

## Architecture

1. **Integer frame addressing (`capture.mjs` + `runtime.js`)**:
   - `capture.mjs` accepts integer `startFrame` (default `0`) and `frameCount` (default `frames`).
   - Each frame steps by integer `frame = startFrame + offset` and invokes `window.__vsSeekFrame(frame, fps)`.
   - `runtime.js` derives virtual time purely from integer division: `virtualMs = (frame * 1000) / fps`, never accumulated floating-point seconds.
2. **Deterministic PRNG & clock contract (`runtime.js`)**:
   - `Date.now()`, `new Date()`, and `performance.now()` read `virtualMs` relative to fixed `EPOCH_MS`.
   - Page-load `Math.random()` starts from a fixed `mulberry32` seed (`1`), so scene initialization is identical across every chunk worker.
   - Each `window.__vsSeekFrame(frame, fps)` call deterministically re-seeds `Math.random()` from the integer frame index, and `window.__vsRandom(seed)` exposes a pure stateless seeded PRNG safe across arbitrary chunk boundaries.
3. **Parallel chunk execution (`src/video_studio/graphics/chunked_render.py`)**:
   - `plan_chunks(total_frames, chunk_frames=90)` partitions `[0, total_frames)` into contiguous, non-overlapping `FrameChunk` ranges.
   - Up to `concurrency` (default `min(4, cpu_count)`, bounded `1..16`) isolated sandboxed Chromium + FFmpeg workers execute in parallel via a local `ProcessPoolExecutor` (`spawn` context), `ThreadPoolExecutor`, or Celery `chord`.
   - Every chunk preserves the full Chromium network blackhole (`--host-resolver-rules=MAP * ~NOTFOUND`, socks5 blackhole proxy, WebRTC lockdown), strict CSP, and per-chunk `verify_video_cadence` verification.
4. **Lossless concat & single-pass audio muxing**:
   - Chunks encode all-intra CFR streams on a fixed integer timescale (`fps * 512`, i.e. 512 ticks/frame) using deterministic constant-QP H.264 (`-c:v libx264 -qp 18 -g 1 -bf 0 -threads 1`) or ProRes 4444 (`transparent=True`).
   - `concat_chunks` stitches ordered chunks losslessly with `ffmpeg -f concat -safe 0 -i chunks.txt -c copy` (zero re-encoding) and verifies stitched cadence with `verify_video_cadence`.
   - `mux_audio_single_pass` muxes canonical 44.1 kHz stereo AAC audio in one pass with `-c:v copy` and verifies both `verify_video_cadence` and `verify_audio_clock`.

## API & CLI Usage

### Creative Render Requests (`POST /v1/creative/renders`)

MP4 render requests accept optional parallelization parameters:

```json
{
  "library_id": "demo",
  "reference": { "design_id": "hero", "revision": 1, "sha256": "..." },
  "format": "mp4",
  "chunk_frames": 90,
  "concurrency": 4
}
```

- `chunk_frames` (optional integer `1..7200`, default `90`): frames rendered per Chromium chunk.
- `concurrency` (optional integer `1..16`, default `min(4, cpu_count)`): max concurrent chunk workers.
- Both fields are rejected (`422`) for non-MP4 still formats (`png`, `jpeg`).

### Benchmark Endpoint & CLI

- **HTTP:** `POST /v1/creative/renders/benchmark` (Bearer auth required)
- **CLI:**

```bash
video-studio renders benchmark --json
video-studio renders benchmark --width 1080 --height 1920 --fps 30 --duration 10 --chunk-frames 75 --concurrency 4 --json
```

Returns serial vs parallel wall-clock timings, `speedup`, lossless `concat_elapsed_s`, `frame_count_match`, `frame_hashes_identical`, `seam_frames`, and `seam_hashes_identical`.
