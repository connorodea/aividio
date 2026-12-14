# AI Music Generation Model License Registry (VS-10-007)

Every AI music track produced by Video Studio (`/v1/music/*`, `video-studio music`) MUST come from a
verified model or paid commercial API whose license explicitly permits commercial use of generated
audio output. Non-commercial open weights (such as Meta MusicGen CC-BY-NC-4.0) are **hard-blocked**
by `src/video_studio/music_gen.py` and rejected with HTTP `422`.

This document is the engineering license registry backing `MUSIC_MODELS` and
`BLOCKED_NON_COMMERCIAL_MODELS` in `src/video_studio/music_gen.py`.

## Permitted Commercial-Use Models

| Model ID | Provider | Upstream Model | Commercial Output Rights | License ID | Paid / Price Config |
|---|---|---|---|---|---|
| `procedural-music-v1` | `procedural` | `video-studio/procedural-music-v1` | **Permitted** — original deterministic polyphonic procedural synthesizer written in-repo (zero third-party weights or samples). Royalty-free for commercial video production and deterministic local test execution. | `video-studio-original-commercial-royalty-free` | Free (`$0.00`) |
| `fal-stable-audio-2.5` | `fal` | `fal-ai/stable-audio-25/text-to-audio` | **Permitted** — Stability AI Stable Audio 2.5 served via fal.ai paid commercial API terms (commercial use of generated output permitted; operator supplies `VS_FAL_API_KEY`). | `stability-ai-commercial-api-via-fal` | Paid (`VS_MUSIC_FAL_USD_PER_SECOND`) |
| `fal-elevenlabs-music` | `fal` | `fal-ai/elevenlabs/music` | **Permitted** — ElevenLabs Music served via fal.ai paid commercial tier (commercial use of original instrumental output permitted; operator supplies `VS_FAL_API_KEY`). | `elevenlabs-commercial-music-api-via-fal` | Paid (`VS_MUSIC_FAL_USD_PER_SECOND`) |
| `replicate-stable-audio-2.5` | `replicate` | `stability-ai/stable-audio-2.5` | **Permitted** — Stability AI Stable Audio 2.5 served via Replicate paid commercial API terms (commercial use of generated output permitted; operator supplies `VS_REPLICATE_API_TOKEN`). | `stability-ai-commercial-api-via-replicate` | Paid (`VS_MUSIC_REPLICATE_USD_PER_SECOND`) |
| `elevenlabs-music-v1` | `elevenlabs` | `music_v1` | **Permitted** — ElevenLabs Paid Commercial Music API (`POST https://api.elevenlabs.io/v1/music`; commercial use of instrumental output permitted on paid plans; operator supplies `VS_ELEVENLABS_API_KEY`). | `elevenlabs-paid-commercial-music-api` | Paid (`VS_MUSIC_ELEVENLABS_USD_PER_SECOND`) |

## Blocked Non-Commercial / Restricted Models

Requests naming any of the following models (or any model absent from the verified registry above)
are rejected with HTTP `422` (`CommercialLicenseError`):

| Model / Family | License / Restriction | Reason Blocked |
|---|---|---|
| `facebook/musicgen-*`, `meta/musicgen-*`, `audiocraft/musicgen*`, `musicgen` | CC-BY-NC-4.0 (weights) | Non-commercial weights; prohibits commercial output use. |
| `riffusion/cc-by-nc`, `riffusion-nc` | CC-BY-NC / CreativeML OpenRAIL-M NC variants | Non-commercial restriction on weights/outputs. |
| `stabilityai/stable-audio-open-1.0`, `stable-audio-open-1.0` | Stability AI Community License (revenue threshold & commercial restrictions) | Self-hosted weights are not unconditionally cleared for commercial resale; use the paid commercial Stable Audio 2.5 API instead. |

## Policy Controls Enforced in Code

1. **Commercial-only allowlist**: `resolve_music_model()` only accepts models present in `MUSIC_MODELS` with `commercial_use_permitted=True`.
2. **Original instrumental audio only**: `instrumental` must be `true`; prompts requesting copyrighted lyrics, song covers, or karaoke backing tracks of existing copyrighted songs are rejected with HTTP `422`.
3. **Budget ledger & explicit approval**: Paid models require `approve_paid=true`, a configured provider credential, and an operator-configured per-second rate (`VS_MUSIC_*_USD_PER_SECOND` — no fixed prices are hard-coded). Spend is reserved and settled in the shared `agent_ledger` via `providers/budget.py` (`CostBudget`) and checked against `spend.py` unified per-plan caps and per-plan monthly track quotas.
4. **Provenance**: Every generated track persists `commercial_use_permitted`, `license_id`, `license_summary`, `license_doc`, `sha256`, and `model_id` in `music_tracks.provenance` and carries that provenance into `timeline.json` when staged into a rendered video.
