# MoneyPrinterTurbo: feature map and ports

Upstream: [harry0703/MoneyPrinterTurbo](https://github.com/harry0703/MoneyPrinterTurbo), MIT License,
Copyright (c) 2024 Harry. Pinned commit `6992380c5e82f07f3e1fc46b90927b6f1c655407` (2026-10-21), the same
commit recorded in [P0_LICENSE_AUDIT.md](../P0_LICENSE_AUDIT.md). Reviewed 2026-10-26.
The local task importer also targets upstream revision `7248b48f4ce89b1601f5aedc07b629792e0d5087`.

MoneyPrinterTurbo (MPT) is a single-user desktop/WebUI app (Streamlit + FastAPI, local config file holding API
keys). Video Studio is a multi-tenant API with quotas, billing and per-tenant storage. So we port *features* into
our provider/pipeline/tenant model; we do not run or embed their app.

## Feature map

Legend: **Have** = equivalent exists; **Ported** = added by this integration; **Gap** = still missing.

| MPT feature | Video Studio equivalent | Status / gap users would notice |
|---|---|---|
| Topic -> script -> voice -> footage -> subtitles -> music -> MP4 | `pipeline.run_pipeline` (+ opt-in director pipeline) | Have |
| WebUI, API, CLI, agent workflows | Next.js dashboard (`web/`), REST API (`docs/API.md`), `video-studio` CLI/TUI | Have |
| Batch generation of many variants | `POST /v1/batches`, `video-studio batch` | Have (one video per topic, not N variants of one topic) |
| Task history | `GET /v1/jobs`, dashboard history | Have |
| Reuse a local MPT task in Studio | `video-studio production import-mpt` | Imports one combined picture variant, narration and editable timed captions |
| Import/export of settings + API keys | — | Not applicable: keys are operator env vars, never per-user files |
| AI script in many languages | OpenRouter script provider (English prompt) | Gap: no `language` option on jobs |
| **Supply your own complete script** | `script` field on `POST /v1/jobs`, `video-studio make --script-file` | **Ported** |
| **Many LLM providers (OpenAI, DeepSeek, Moonshot, Qwen, Groq, Ollama, LiteLLM, OneAPI, ...)** | `VS_SCRIPT_PROVIDER=openai_compatible` + `VS_LLM_BASE_URL` / `VS_LLM_API_KEY` / `VS_LLM_MODEL` | **Ported** (any OpenAI-compatible endpoint; OpenRouter stays the default for `openrouter`) |
| Native Gemini / Anthropic / Azure SDKs | Reachable through OpenRouter or any OpenAI-compatible gateway | Have (via gateway) |
| Pexels stock video | `PexelsMediaProvider` | Have |
| **Pixabay stock video** | `PixabayMediaProvider`, `VS_MEDIA_PROVIDER=pixabay` (falls back to Pexels when both keys are set) | **Ported** |
| Coverr stock video | — | Gap (needs a Coverr API key and their attribution terms; not ported) |
| Upload own images/videos as footage | Uploads exist for *captioning* a talking-head video only | Gap: no "use my clips as B-roll" |
| AI video materials (MiniMax, Seedance, WaveSpeed, OFox, MuAPI, ...) | fal.ai images + LTX clips; Replicate in progress (DEC-0007) | Have (different vendors) |
| Clip duration / ordering controls | One visual per sentence, motion pattern from the template | Gap: no per-job max clip length |
| Voiceover: auto / uploaded audio / none | TTS narration only | Gap: no "bring your own voiceover" |
| TTS: Edge TTS, Azure, ElevenLabs, Gemini, MiniMax, Kokoro, Fish Audio, ... | eSpeak NG, Kokoro (sidecar) | Gap: few voices. Edge TTS not ported (unofficial Microsoft endpoint, LGPL-3 client) |
| Voice samples / previews | — | Gap |
| Subtitles: font, position, colour, size, outline, background | Templates + 5 animated caption styles (`GET /v1/caption-styles`) | Partial: styles are presets; no per-job colour/size/position override |
| Whisper subtitle timing | `VS_CAPTION_TIMING=whisper` (faster-whisper) | Have |
| BGM: random / local file / AI music, volume | Ducked music bed from the FilmFusion effects pack, per-template gain | Partial: no per-job music choice or volume |
| 9:16, 16:9, 1:1 output | 9:16 render + `POST /v1/jobs/{id}/exports` (vertical, square, landscape) | Have |
| Publish to TikTok / Instagram / YouTube Shorts | YouTube (official API) | Partial: no TikTok/Instagram |
| Editable local video projects | `POST /v1/jobs/{id}/edits` (timeline edits) | Have |

## What was ported

| Item | Our files | Upstream source | License |
|---|---|---|---|
| Sentence splitting for user scripts (keeps `2.5` and `1,000` intact, splits on CJK and Latin punctuation) | `src/video_studio/script_text.py` | `app/utils/utils.py::split_string_by_punctuations`, `app/models/const.py::PUNCTUATIONS` | MIT, adapted |
| Pixabay video search + rendition choice | `src/video_studio/providers/pixabay.py` | `app/services/material.py::search_videos_pixabay` | MIT, adapted |
| Custom-script jobs | `api.py` (`JobCreate.script`), `jobs.py`, `pipeline.py`, `cli.py` | Feature idea (`video_script` param); our implementation | Ours |
| OpenAI-compatible LLM endpoint | `config.py`, `pipeline.build_providers`, `providers/openrouter_script.py` (label) | Feature idea (`llm_provider` list); our implementation | Ours |

Adapted files carry an attribution header; the MIT notice is in [`THIRD_PARTY_NOTICES.md`](../../THIRD_PARTY_NOTICES.md).

## What was not taken, and why

| Upstream item | Reason |
|---|---|
| `resource/songs/*.mp3` (29 tracks) | No license. Their README says the tracks come from YouTube videos. Unlicensed assets are not allowed. |
| `resource/fonts/MicrosoftYaHei*.ttc`, `STHeiti*.ttc` | Proprietary Microsoft / Apple fonts. |
| `resource/fonts/BeVietnamPro*`, `Charm*`, `UTM Kabel KT.ttf` | Shipped without license files. The first two are OFL upstream, but the copies here carry no license text, so we do not take them. |
| Edge TTS voice service | Uses an undocumented Microsoft endpoint; the `edge-tts` client is LGPL-3. Needs a ToS review first. |
| Streamlit WebUI, local config/key storage | Single-user design; conflicts with tenant isolation and env-only secrets. |
| Sponsor integrations (Kimi OAuth, ofox, muapi, metaso, etc.) | Vendor-specific; we route models through OpenRouter / OpenAI-compatible endpoints instead. |

## Using the ported features

### Import an existing task

Point Studio at the original MPT task folder. For variant 2, run

```sh
video-studio production import-mpt /path/to/storage/tasks/TASK_ID ./studio-project --variant 2 --render
```

The three inputs are `combined-2.mp4`, `audio.mp3` and `subtitle.srt`. Variant 1 is the default.
MPT writes the combined footage before its subtitle and audio mix. Studio keeps the cuts in that
picture track, copies the source files, and records picture and narration hashes in `timeline.json`.
Each subtitle becomes an editable Studio caption at its original time. To include a background score,
add it as a separate asset in Studio. The input narration stem contains MPT's original spoken audio.
[Upstream task writer](https://github.com/harry0703/MoneyPrinterTurbo/blob/7248b48f4ce89b1601f5aedc07b629792e0d5087/app/services/task.py)

Choose a new output directory. Without `--render`, the command writes the editable project.
With `--render`, it also produces and checks `output.mp4`. Use the clean combined footage and
timed SRT from the same MPT task. The source needs a Studio-supported canvas and a whole-number
frame rate from 12 to 60 fps. Studio checks the MP4 and MP3 file contents and measures the decoded
narration after MP3 encoder padding. The picture and narration must end within one video frame.
The optional render uses local FFmpeg and makes no provider API calls.

### Writing and sourcing scenes

**Own script** (API): `POST /v1/jobs` with `{"topic": "Why the sky is blue", "script": "Sunlight is white. ..."}`.
The topic becomes the title and stock-footage search term. Generated imagery uses the current scene's
own sentences. A scene's explicit visual note takes precedence for both generation and stock search.
Limits: 20-5000 characters, at most 40 sentences. Research/fact-checking is skipped for custom scripts, and a script
that reads as medical is refused (it would not be fact-checked). The director pipeline does not run for these jobs
(it would rewrite the script). CLI: `video-studio make "Why the sky is blue" --script-file script.txt`.

**Pixabay**: set `VS_MEDIA_PROVIDER=pixabay` and `VS_PIXABAY_API_KEY`. Content is under the Pixabay Content License
(free commercial use, no attribution required); we still store the author and page URL as provenance. If
`VS_PEXELS_API_KEY` is also set, a Pixabay miss falls back to Pexels.

**Other LLMs**: `VS_SCRIPT_PROVIDER=openai_compatible`, `VS_LLM_BASE_URL` (for example
`https://api.deepseek.com/v1`, `https://api.openai.com/v1`, `http://localhost:11434/v1` for Ollama),
`VS_LLM_MODEL`, and `VS_LLM_API_KEY` (optional for local runtimes). These are operator settings, not per-tenant.
