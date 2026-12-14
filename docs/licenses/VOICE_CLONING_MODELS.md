# Commercial Voice Cloning, Voice Design, and Voice Changer Model Licenses (VS-10-006)

Checked against upstream GitHub / Hugging Face license declarations. Only permissive commercial-use models are enabled
in `src/video_studio/voice_cloning.py`; non-commercial models are explicitly blocked server-side with HTTP `422`.

## Permitted Commercial Models

| Model ID | Upstream | License | Capabilities | Commercial Use | Notes |
|---|---|---|---|---|---|
| `openvoice-v2` | `myshell-ai/OpenVoice` | MIT | `clone`, `change` | Permitted | Tone-color voice cloning & conversion; commercial output permitted. |
| `voicebox-clone` | `jamiepine/voicebox` | MIT | `clone`, `change` | Permitted | Tenant-hosted BYO Voicebox server over HTTPS REST (`docs/VOICEBOX.md`); no code vendored. |
| `qwen3-tts-clone` | `Qwen/Qwen3-TTS-12Hz-1.7B-Base` | Apache-2.0 | `clone` | Permitted | Commercial zero-shot voice cloning weights. |
| `chatterbox-tts` | `resemble-ai/chatterbox` | MIT | `clone` | Permitted | Expressive voice cloning under MIT. |
| `kokoro-design` | `hexgrad/Kokoro-82M` | Apache-2.0 | `design` | Permitted | Commercial synthetic voice base with deterministic prompt-driven acoustic shaping. |
| `qwen3-tts-design` | `Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign` | Apache-2.0 | `design` | Permitted | Commercial text-prompt voice design weights. |
| `voicebox-design` | `jamiepine/voicebox` | MIT | `design` | Permitted | Tenant-hosted BYO Voicebox designed voice profile. |

## Explicitly Blocked Non-Commercial Models

Requests specifying any of the following IDs are refused server-side (`HTTP 422`):

| Model ID | Reason Blocked |
|---|---|
| `xtts-v2`, `coqui-xtts`, `coqui-xtts-v2` | Coqui Public Model License (CPML) — non-commercial only |
| `fish-speech-cc-by-nc` | CC-BY-NC-SA-4.0 — non-commercial only |
| `rvc-noncommercial`, `bark-nc`, `tortoise-nc` | Non-commercial weights — commercial use prohibited |

## Consent, Anti-Impersonation, and Watermarking Policy

1. **Self-only cloning**: `POST /v1/voice-studio/voices/clone` requires `consent_attestation.is_account_holder=true`,
   `attested=true`, a server-issued `consent_phrase_id` (`GET /v1/voice-studio/consent-phrase`), a separate tenant-owned
   ready audio recording (`consent_recording_upload_id`) verified for non-silent audible speech, and a matching
   `recorded_transcript`.
2. **No impersonation of public figures**: names, descriptions, and speaker fields are screened across cloning, design,
   and voice-changer routes; public-figure names and impersonation prompts are rejected with `HTTP 422`.
3. **Tenant privacy & erasure**: custom voices (`custom:<uuid>`) are visible only to their owning tenant (`HTTP 404`
   for any other tenant) and `DELETE /v1/voice-studio/voices/{id}` removes both database records and on-disk files.
4. **Watermarking & provenance**: every synthesized preview, narration, converted audio/video, and rendered MP4 using a
   custom voice embeds container AI-disclosure metadata (`ai_generated=true`, `ai_voice_id`, `ai_model`, `ai_license`,
   `ai_watermark_id`, `c2pa_action`), an inaudible deterministic spectral watermark (`vs-audio-wm-v1`), and a
   `provenance.json` / `timeline.json` record.
