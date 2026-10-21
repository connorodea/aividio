# P0 License Audit — Video Studio

**Status**: In Progress  
**Last Updated**: 2026-10-21

## Scope

Audit FOSS dependencies and model weights against commercial usage terms. Verify FFmpeg build and GPL/LGPL compatibility.

## Candidates Reviewed

### ✅ Approved — MIT/Apache-2.0

- **faster-whisper** (MIT) — ASR transcription
  - Dependency: `openai-whisper` (MIT)
  - Model weights: CC-BY-NC-4.0 (non-commercial) — **BLOCKER: requires license exception for commercial use**
  
### ⚠️ Blocked — Non-Commercial Restrictions

- **OpenAI Whisper model weights** — CC-BY-NC-4.0
  - **Decision**: Use Piper TTS + open ASR models instead
  - Alternatives: `nemo-models` (Apache 2.0) or open Vosk/Silero models

### ⏳ Pending Verification

- **MoneyPrinterTurbo** — Claimed MIT, requires source pinning and transitive dependency check
- **FFmpeg** — LGPL/GPL binary configuration must be verified (–enable-gpl, –enable-libx264 implications)
- **ClipCaptionAI** — License status unclear in repo
- **Remotion** — Commercial license review required before adoption

## Recommendation

**Postpone upstream integration pending explicit vendor review and legal sign-off.**

Use in-house implementations for:
1. Script generation (LLM-based via Claude API)
2. Caption generation and layout
3. Voiceover (Piper TTS with Apache models)
4. Footage selection (keyword + metadata search, no third-party feeds initially)

## Next Steps

1. Verify FFmpeg LGPL build with counsel
2. Pin and vendor MoneyPrinterTurbo source at audit-verified commit
3. Document all model weight licenses in binary artifacts
4. Create CI gate to prevent unlicensed weights from shipping
