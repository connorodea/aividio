# Media Tools

Single-purpose media processing tools behind one shared Python contract (`video_studio.tools.base.Tool`), one HTTP API (`/v1/tools`), one CLI group (`video-studio tools`), and two MCP tools (`tools_list`, `tools_run`).

## Scope & Distinction from `agent/tools.py`

`src/video_studio/tools/` is intentionally **distinct from `src/video_studio/agent/tools.py`**:

- **`src/video_studio/tools/` (this subsystem)** is the registry of standalone media-processing operations (trim, merge, speed-ramp, extract-audio, color-correct, video-diff, plus optional image/segmentation/enhancement/audio/generative tools added by sibling modules). Each tool implements `video_studio.tools.base.Tool`, runs asynchronously on the worker through the shared `video_studio.studio.jobs.RUNNERS["tool_run"]` registry, persists outputs as tenant assets, and issues signed download links via `video_studio.storage.sign(..., kind="tool_run")`.
- **`src/video_studio/agent/tools.py`** is the server's conversational LLM agent tool catalog (used by `/v1/agent/...`). Those tools wrap existing HTTP route handlers with per-conversation grants, approval modes (`auto` / `check_first` / `ask`), and untrusted-data framing; they never return bearer download links to the model.

## Surfaces

- **HTTP API**: `GET /v1/tools`, `GET /v1/tools/{name}`, `POST /v1/tools/{name}/runs` (202 async job via the worker `studio/jobs.py` runner registry, tenant-scoped, quota-checked; inputs may be upload UUIDs, B-roll asset names, or public `https://` URLs; outputs are stored as tenant assets and downloadable via `GET /v1/jobs/{id}/files` — which returns signed `/v1/media/{token}` links using `storage.sign`/`storage.verify` with `kind="tool_run"` — or via Bearer-authenticated `GET /v1/tools/runs/{job_id}/files/{filename}`).
- **CLI**:
  - `video-studio tools list [--category video|audio|image] [--local] [--json]`
  - `video-studio tools show <name> [--local] [--json]`
  - `video-studio tools run <name> --in FILE|ASSET [--param k=v ...] [--params JSON] [-o OUT] [--wait] [--local] [--json]`
- **MCP**: `tools_list`, `tools_run`.

## Built-in FFmpeg CPU Tools (`video_studio.tools.video_basic`)

All tools below run locally on CPU using `video_studio.render._ffmpeg`, `video_studio.render.cpu_limits`, and `video_studio.render.probe` (plus Pillow/NumPy for gray-world white-balance sampling), requiring no GPU or external paid APIs.

| Tool | Category | Description |
|---|---|---|
| `video-trim` | video | Cuts a video to a start/end or start/duration window using either frame-accurate H.264/AAC re-encoding or fast stream copy. |
| `clip-merge` | video | Normalizes resolution, frame rate, pixel format, and stereo audio across two or more clips, then joins them with hard cuts or an ffmpeg `xfade`/`acrossfade` transition. |
| `speed-ramp` | video | Retimes a clip along a constant speed or keyframed speed curve while keeping audio pitch intact through chained `atempo` filters. |
| `frame-extract` | video | Exports PNG frames at fixed intervals, explicit timestamps, or detected scene cuts (wrapping `video_studio.scenes.detect_scenes`). |
| `extract-audio` | audio | Strips the primary audio stream from video or audio media into MP3, WAV, or AAC with optional bitrate, sample rate, channel count, and time window. |
| `audio-separate` | audio | Splits multi-track or multi-channel media into individual track files and/or per-channel mono audio files (`wav`, `mp3`, or `aac`). |
| `color-correct` | video | Applies ffmpeg auto-levels (`normalize`), gray-world auto white balance (`colorbalance`), manual exposure/saturation/gamma (`eq`), and optional `.cube` 3D LUT grading (`lut3d`). |
| `video-diff` | video | Measures per-frame SSIM and PSNR between two videos, writes a JSON quality report, and optionally renders an amplified difference heatmap MP4. |

> **Note on GIF, green-screen, and safe-zone tools:** Palette GIF export, green-screen caption export, and 9:16 platform safe-zone checks are owned by the dedicated VS-08-009 (`export_formats`) and VS-09-005 (`public_tools`) tracks rather than duplicated in `video_basic.py`.
