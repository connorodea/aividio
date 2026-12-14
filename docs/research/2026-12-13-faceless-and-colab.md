# Faceless YouTube Channel Factory & Owner-Only Colab GPU Compute (2026-12-13)

Research synthesis mapping two owner reference workflows into first-class AIVIDIO capabilities:
- Source A: `docs/research/2026-12-13-faceless-channel-flow-transcript.txt` (multi-channel faceless YouTube production driven by an autonomous agent with persistent channel identity, style-frame drift checks, self-review, phone-size thumbnail legibility checks, region edits, batch episodes, and channel art).
- Source B: `docs/research/2026-12-13-gemini-colab-gpu-transcript.txt` (leveraging bundled Google Colab GPU compute units included in Gemini Pro / Ultra plans via Google's official `googlecolab/colab-mcp` for ComfyUI open-model generation and headless Blender Cycles OptiX 3D rendering).

## 1. End-to-End Mapped Flow

```mermaid
flowchart LR
    W1["1. Niche Research\n(outliers + demand)"] --> W2["2. Style Frame\n(look prompt -> PNG + StyleBible)"]
    W2 --> W3["3. Voice Audition\n(2 narrator samples)"]
    W3 --> CB["4. Save Channel Brain\n(niche, style frame, voice, 5-beat template, character)"]
    CB --> EP["5. Episode Pipeline\n(agent task list -> script -> scenes)"]
    EP --> QA["6. Style-Drift QA\n(similarity vs style frame + character check)\nbounded budget-ledgered retries"]
    QA --> SR["7. Self-Review\n(redo 1 weakest scene if below target)"]
    SR --> ST["8. Voice + Stitch\n(canonical video_studio.render MP4)"]
    ST --> PK["9. Packaging\n(3 thumbnails + phone 168x94/320x180 check + region edit)"]
    PK --> HG["10. Human Approval Gate\n(publish_authorized=false until approved)"]
    CB --> ART["Channel Art\n(800x800 PFP + 2560x1440 Banner)"]
    CB --> BATCH["Batch N Topics\n(all inherit Channel Brain)"]
    EP -. "Optional owner R&D GPU\n(VS_COLAB_ENABLED=true)" .-> COLAB["Colab GPU Backend\n(ComfyUI Apache-2.0 models + Blender Cycles OptiX)\nalways disconnect/delete runtime"]
```

## 2. Capability Audit: What AIVIDIO Already Had vs. What This Lane Added

| Stage / Capability | Already in AIVIDIO (`origin/main`, trains 1–13) | Added by `feat/channel-studio` |
|---|---|---|
| Channel profile & versioned style bible | `channels.py` (`ChannelProfile`, `ChannelProfileVersion`), `style_bible.py` (`StyleBible`), `film_styles.py` | `ChannelStudio` ("Channel Brain") extending `ChannelProfile` with canonical `style_frame.png` + perceptual fingerprint, 5-beat script template, packaging rules, drift threshold, retry cap, and per-episode USD cap. Syncs into `ChannelProfile` so jobs/publications interoperate. |
| Consistent characters | `characters.py` (VS-10-008: SVG rigs, doodle lock sheets, consented photo references, `identity_hash`) | Channel Brain binds optional `character_id` (ownership-verified) and feeds character identity consistency checks into style-drift QA and thumbnail generation. |
| Niche / outlier / demand research | `intel/niche_research.py`, `intel/topic_demand.py`, `intel/outliers.py`, `intel_service.py` (VS-09-008 / VS-09-011) | Wizard Step 1 (`POST /v1/channel-studio/wizard/research-niches`) reuses `score_topic`, `specificity_score`, `demand_score`, `trend_slope` to rank candidate niches with outlier ratios, volume estimates, and episode ideas. |
| Narrator voice audition | `voices.py` (Kokoro catalogue), `providers/offline.py` (`EspeakTTS`), Fish Audio, Deepgram, Voicebox | Wizard Step 3 (`POST /v1/channel-studio/wizard/voice-samples`) synthesizes 2 contrasting samples (e.g. `calm` vs `playful`) as playable WAVs so the creator picks one narrator voice for the channel. |
| Autonomous episode production | `director/` pipeline, `film.py`, `timeline.py`, `render.py` (`render`, `verify_output`) | `produce_episode()` writes an explicit 9-stage agent `task_list`, generates a 5-beat script (`strange_hook`, `the_fact`, `how_it_works`, `twist`, `final_fact`), runs **Style-Drift QA** against the style frame with bounded, budget-ledgered retries, runs a **self-review** pass that redoes one weakest scene if it improves score, stitches a real playable MP4 via `video_studio.render`, and pauses at a human approval gate (`publish_authorized=False`). |
| Multi-topic batching | `POST /v1/batches`, `Batch` table | `POST /v1/channel-studio/channels/{id}/batches` accepts up to 25 topics in one request and produces N episodes inheriting the exact Channel Brain snapshot. |
| Packaging & thumbnails | `POST /v1/films/{id}/thumbnails`, `POST /v1/films/{id}/titles`, `tools/generative.py` (`flux-pro/v1/fill`) | Generates 3 distinct character-consistent thumbnail concepts + 4 title ideas, runs a **Phone-Size Legibility Check** downscaling to `168x94` and `320x180` (scoring contrast, text size, subject prominence), and supports **region-targeted edits** ("brighten only X") with zero pixel change outside the mask (`outside_mask_max_diff == 0`). |
| Channel art | None | `POST /v1/channel-studio/channels/{id}/art` renders an `800x800` profile picture and `2560x1440` YouTube banner (with `1546x423` safe-zone showcase) in the channel's exact palette/style. |
| Multi-channel per tenant | `ChannelProfile` per tenant | Unlimited independent `ChannelStudio` brains per tenant with strict UUID-scoped storage and 404 cross-tenant isolation. |
| Owner GPU compute (Colab) | Local CPU/FFmpeg, Sculta 3D (`model3d.py`), paid Replicate/fal | Owner-only `colab_compute.py` gated behind `VS_COLAB_ENABLED` (default `false`), audited commercial-only open-model registry, ComfyUI + headless Blender Cycles OptiX dispatch via `googlecolab/colab-mcp`, mandatory `finally` disconnect/delete session hygiene, and compute-unit logging. |

## 3. Colab Terms of Service & Model Licensing Notes

### Consumer Colab Terms Boundary (Owner/Internal Use Only)
- Google AI Pro ($20/mo, ~200 compute units) and Gemini Ultra ($100/mo, larger monthly CU grant with 90-day rollover and background execution) include consumer Colab GPU units (T4, L4, A100, H100) with a hard cap (no surprise overage billing).
- **Hard policy boundary**: Consumer Google Colab runtimes are strictly for the **owner's own production, prototyping, and R&D**. They must **never** be exposed as a multi-tenant production serving backend for paying AIVIDIO customers.
- Enforcement in code:
  1. `VS_COLAB_ENABLED` defaults to `false` (every execution route returns HTTP `503`).
  2. `VS_COLAB_OWNER_TENANT_IDS` restricts execution to explicitly listed owner tenant UUIDs (non-owner tenants get HTTP `403`).
  3. Every status/job response embeds `intended_use: "owner_internal_rd_only"` and `multi_tenant_customer_serving_allowed: false`.
  4. For multi-tenant customer serving, use dedicated commercial GPU APIs (Replicate, fal.ai, dedicated cloud GPUs) instead of consumer Colab.

### Commercially Licensed Open Models Only
Every model allowed by `video_studio.colab_compute` is verified against an explicit allowlist and blocklist:

| Model ID | Upstream Repo | Verified License (SPDX) | Commercial OK | Min GPU | Notes |
|---|---|---|---|---|---|
| `flux.1-schnell` | `black-forest-labs/FLUX.1-schnell` | `Apache-2.0` | Yes | T4 (16GB) | Fast 4-step image gen. **Never** swap in `FLUX.1-dev` (non-commercial). |
| `wan-2.1-t2v-1.3b` | `Wan-AI/Wan2.1-T2V-1.3B` | `Apache-2.0` | Yes | T4 (12GB) | Lightweight open T2V. |
| `wan-2.1-t2v-14b` | `Wan-AI/Wan2.1-T2V-14B` | `Apache-2.0` | Yes | A100 (40GB) | High-fidelity open T2V. |
| `wan-2.1-i2v-14b` | `Wan-AI/Wan2.1-I2V-14B-480P` | `Apache-2.0` | Yes | A100 (40GB) | Animates style frames into video clips. |
| `wan-2.2-ti2v-5b` | `Wan-AI/Wan2.2-TI2V-5B` | `Apache-2.0` | Yes | L4 (24GB) | 5B T/I2V fitting a single L4. |
| `ltx-video-2b` | `Lightricks/LTX-Video` | `Apache-2.0` | Yes | L4 (16GB) | Fast open video diffusion. |
| `real-esrgan-x4` | `xinntao/Real-ESRGAN` | `BSD-3-Clause` | Yes | T4 (6GB) | 4x image upscaler. |
| `blender-cycles-optix` | `blender/blender` (external headless CLI) | `GPL-3.0-or-later` (renders user-owned) | Yes | L4 (16GB) | Headless Cycles OptiX 3D scenes & camera orbits; rendered outputs belong to the creator. |

**Explicitly blocked** (`HTTP 422` `ColabLicenseError`): `flux.1-dev`, `flux-dev`, `flux-fill-dev`, `bria-rmbg-2.0`, `insightface`, `sd3-medium`, `xtts`/`coqui`, and ComfyUI paid external API ("yellow crown") nodes (`ComfyAPI*`, `KlingApi*`, `RunwayApi*`, `OpenAIImageApi*`, `LumaApi*`).

### Session Hygiene
- Every Colab job wraps execution in `try / finally`: when `VS_COLAB_AUTO_DISCONNECT=true` (default), `disconnect_and_delete()` is invoked immediately upon completion **or failure**, preventing idle GPU compute-unit burn.
- Manual cleanup is also exposed via `POST /v1/colab/sessions/{session_id}/disconnect` and `video-studio colab disconnect <session_id>`.
- Compute units used and approximate USD equivalent (`~$0.10/CU` reference) are logged per job in `colab_compute_jobs` and summarized via `GET /v1/colab/usage`.
