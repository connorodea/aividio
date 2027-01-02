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

## Image Tools (`video_studio.tools.image_basic`)

Pure-CPU Pillow/NumPy image utilities (no GPU or paid external APIs):

| Tool | Category | Description |
|---|---|---|
| `social-resize` | image | Resize an image to Instagram, TikTok, YouTube, X, LinkedIn, or Pinterest presets (or custom dimensions) using `fit`, `fill`, or saliency `smart-crop`. |
| `checkerboard` | image | Generate a checkerboard pattern image with configurable canvas dimensions, square pitch, and two alternating colors including alpha transparency. |
| `color-extract` | image | Extract a deterministic k-means dominant color palette with hex/RGB/percentages plus a labeled palette swatch PNG. |
| `coordinate-find` | image | Locate pixel and normalized percent coordinates (with bounding boxes and match scores) of a target RGB color or template patch inside an image. |
| `speech-bubble` | image | Draw a speech or thought bubble with an angled tail and auto-wrapped text on an input image or transparent canvas. |
| `image-board` | image | Compose multiple input images into a grid moodboard with configurable columns, tile dimensions, gutters, padding, rounded corners, optional header title, and per-tile captions. |

## Segmentation & Background Removal (`video_studio.tools.segment`)

Hosted-first (`fal`/`replicate` via BiRefNet MIT and Meta SAM 2 Apache-2.0) with optional local `rembg` (`segment` extra). Non-commercial weights (such as BRIA RMBG-2.0) are explicitly refused.

| Tool | Category | Description |
|---|---|---|
| `bg-remove-image` | image | Remove image background to transparent PNG/WebP, solid composite, and optional grayscale alpha mask. |
| `bg-remove-product` | image | Isolate a product cutout with tight crop, margin/square canvas, optional drop or contact shadow, and white/transparent/custom background. |
| `bg-remove-video` | video | Per-frame video matting with motion-adaptive temporal smoothing (ProRes 4444 `.mov`, VP9 WebM alpha, or H.264 composite preserving audio). |
| `video-mask` | video | Promptable video object tracking & segmentation (SAM 2 Apache-2.0) from click points and/or bounding boxes (`masks.json` + mask video). |
| `text-behind-subject` | video | Render styled text and/or overlay graphics sandwiched between background and segmented foreground subject for images and videos. |

## Enhancement (`video_studio.tools.enhance`)

Hosted-first (`replicate`/`fal`) for GPU models with CPU fallbacks. Depth Anything V2 Small (Apache-2.0) ONLY — Base/Large CC-BY-NC checkpoints are explicitly refused. Denoise/loudness delegates to the single canonical `video_studio.studio.audio_fx` pipeline (`denoise_audio` / `cleanup_audio`).

| Tool | Category | Description |
|---|---|---|
| `video-upscale` | video | Real-ESRGAN (BSD-3-Clause) 2x/4x video upscaling preserving frame rate and audio. |
| `frame-interpolate` | video | RIFE (MIT) or local FFmpeg `minterpolate` frame-rate multiplication / slow-motion with `atempo` audio sync. |
| `depth-map` | image | Depth Anything V2 Small (Apache-2.0) or MiDaS (MIT) monocular depth maps for images/videos with colormaps and inversion. |
| `pose-map` | image | MediaPipe Pose (Apache-2.0) 33-landmark body pose JSON and skeleton overlay (OpenPose is never used). |
| `noise-remove` | audio | Audio/video track denoising via `studio.audio_fx.denoise_audio` (`afftdn` / RNNoise `arnndn`) or DeepFilterNet (MIT/Apache-2.0) with optional speech EQ and two-pass EBU R128 loudness normalization. |

## Audio AI & Synthesis (`video_studio.tools.audio_ai`)

Unifies transcription onto `video_studio.align.WhisperAligner` (plus Deepgram Nova-3), procedural SFX onto `video_studio.film_sfx`, TTS onto existing `video_studio.providers` (`DeepgramTTS`, `FishAudioTTS`, `KokoroProcessTTS`, `EspeakTTS`), Demucs v4 (MIT) stem splitting, and OpenVoice v2 (MIT) voice conversion with mandatory consent attestation and container AI-disclosure tags.

| Tool | Category | Description |
|---|---|---|
| `stem-split` | audio | 4-stem (`vocals`, `drums`, `bass`, `other`) or 2-stem source separation via Demucs v4 (MIT; hosted Replicate/fal or optional local `demucs`). |
| `vocal-remove` | audio | 2-stem vocal/instrumental separation convenience wrapper around Demucs v4 (MIT). |
| `transcribe` | audio | Word-level transcription to JSON/SRT/VTT/TXT via Deepgram Nova-3 or `video_studio.align.WhisperAligner`. |
| `tts` | audio | Text-to-speech wrapping Deepgram Aura, Fish Audio, Kokoro, or eSpeak NG. |
| `voice-convert` | audio | Voice conversion via OpenVoice v2 (MIT) with mandatory consent attestation and embedded container AI disclosure metadata. |
| `sfx-generate` | audio | Deterministic offline procedural SFX via `video_studio.film_sfx` (8 presets) plus optional commercial hosted fal.ai/ElevenLabs SFX. |

## Beat & Music Analysis (`video_studio.tools.beats`)

Reclassified from a standalone motion engine into a pure audio analysis tool using `librosa` (ISC, optional `beats` extra) and `video_studio.render._ffmpeg` / `render.probe`. Emits tempo, beat times, onset strength, structural sections, and frame-aligned beat cut boundaries (`beats.json`) for downstream `timeline.py` / `render.py` edits.

| Tool | Category | Description |
|---|---|---|
| `beat-analyze` | audio | Detect tempo (BPM), beat times, onset strength, structural sections, and frame-aligned beat cut segments using librosa (ISC). |

## Generative Media (`video_studio.tools.generative`)

Commercially licensed hosted models (FLUX.1 [pro] Fill, LaMa Apache-2.0, Wan 2.1 VACE Apache-2.0, Wan 2.2 S2V Apache-2.0, VEED Fabric 1.0) with canonical pricing, persisted spend reservations, request IDs, and settlement reconciliation through `video_studio.providers.budget.CostBudget` (zero duplicate pricing tables). Enforces rights attestations (refusing third-party marks) and subject consent attestations + container AI disclosure metadata. Non-commercial and InsightFace-dependent checkpoints are explicitly refused.

| Tool | Category | Description |
|---|---|---|
| `bg-extend` | image | Outpaint an image canvas to a new aspect ratio or size via commercial FLUX.1 [pro] Fill with persisted budget reservation. |
| `object-remove` | image | Rights-attested image object removal via Apache-2.0 LaMa (local or Replicate) or fal.ai fill; refuses third-party marks. |
| `object-remove-video` | video | Rights-attested video object removal via Apache-2.0 Wan 2.1 VACE (ProPainter/DiffuEraser refused). |
| `talking-photo` | video | Consent-attested lip-synced talking portrait (Wan 2.2 S2V Apache-2.0 or VEED Fabric 1.0) with embedded container AI disclosure tags. |

## HappyWan

Use the hosted Alibaba model through Aividio's media tools. Each finished job produces a playable MP4, a tenant-owned asset ID for later editing, and a signed download link.

| Tool | Media inputs | Prompt |
|---|---|---|
| `happywan-generate` | None | Required |
| `happywan-animate` | `image` for the opening frame, `last_image` for the closing frame, or both | Optional |
| `happywan-edit` | `video` plus optional image and audio references | Required, up to 5,000 characters |
| `happywan-reference` | One or more image, video, or audio references | Optional |

Set `VS_PROTOFACE_API_KEY` on the API and worker, or in the local CLI environment for `--local`. The key needs `runs:read` and `runs:write`. Only send media you have permission to share with Protoface. [Protoface terms](https://www.protoface.com/terms/terms-and-conditions)

Generate a five-second vertical clip through the Aividio API and download the result.

```sh
aividio tools run happywan-generate --param 'prompt=A paper windmill turns in a light breeze' \
  --param aspect_ratio=9:16 --param duration=5 --wait --out windmill.mp4
```

Edit a file and keep its original audio.

```sh
aividio tools run happywan-edit --in video=source.mp4 --param 'prompt=Warm the scene lighting' \
  --param generate_audio=false --wait --out edited.mp4
```

For the HTTP API, send `POST /v1/tools/<tool>/runs` with `inputs` and `params`. Each input accepts a tenant upload ID, library asset name, or public HTTPS URL. Number references within each media type, such as `reference_image_1`, `reference_image_2`, or `reference_audio_1`. The prompt can refer to them as `@Image1`, `@Image2`, or `@Audio1`. Use an Aividio `Idempotency-Key` header when retrying the same submission. The worker also records the provider run ID.

Text, animation, and reference runs accept 2–45 seconds and default to five seconds at 720p. Edits follow the source timing and framing. Available resolution settings are `480p`, `720p`, `1080p`, and `4k`. Set `generate_audio=false` for silent generation or to preserve source audio in an edit. [HappyWan model contract](https://www.protoface.com/models/alibaba-happywan)

Aividio reads the current catalog price before submitting. The default limit is $1 per job, configurable with `VS_PROTOFACE_MAX_USD_PER_JOB`. A caller can lower it with `max_cost_usd`. Reference video adds an input charge. Aividio refuses combinations without a published rate, including 4K with reference video when its input rate is missing. Economy requests reserve the standard rate and use the final charge reported by Protoface. `VS_PROTOFACE_TIMEOUT_S` defaults to 600 seconds for polling. [Run and billing details](https://docs.protoface.com/guides/runs)
