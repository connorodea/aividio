# FilmFusion / YouTube Automation Consolidation

## Canonical repository

`connorodea/YoutubeAutomation` is the canonical production repository.

This repository now contains both:

1. The proven, file-oriented reference-video pipeline at the repo root.
2. The larger `aividio/` application with Typer/Rich CLI, FastAPI dashboard,
   persistence, queues, agents, effects, SEO, publishing, and multi-platform
   infrastructure.

The goal is one production system, not multiple competing rewrites.

## Source repositories reviewed

| Repository | Disposition |
| --- | --- |
| `FilmFusion` | UI/design source. Keep the v0 frontend separate unless a concrete UI component is promoted. |
| `YoutubeAutomation` | Canonical engine and monorepo. |
| `aividio` | Already imported under `YoutubeAutomation/aividio`; use as the application layer. |
| `youtube-ai-cli` | Reuse concepts such as Ken Burns/transitions only where they improve the canonical renderer. |
| `AI_VIDEO_AUTOMATION` | Architecture/reference implementation; do not duplicate its second pipeline. |
| `ai_video_automation_july2025` | UI prototype; reference only. |
| `ai-youtube-pipeline-deepinfra` | Reuse provider/scheduler ideas through adapters; do not create another orchestrator. |
| `text2youtube`, `MoneyPrinterTurbo`, `editly`, `openshot-qt` and similar forks | Treat as external prior art/dependencies. Do not wholesale vendor into the canonical repository. |

## Canonical production flow

```
reference video
  -> format_spec.py / video2pdf.py
  -> channel config
  -> script_gen.py
  -> voice_gen.py
  -> captions_gen.py
  -> video_assemble.py
  -> thumbnail_gen.py
  -> publish.py
```

The AIVIDIO application layer can provide API, dashboard, jobs, agents, effects,
SEO, batch operations, and distribution around this flow.

## Unified CLI

Install the application in editable mode:

```bash
cd aividio
python -m pip install -e .
```

Both command names point to the same application:

```bash
aividio --help
filmfusion --help
```

Typing either name with no arguments on a TTY drops into an **interactive shell**
(no inline flags needed): full command lines, a numbered menu (`menu`), interactive
prompting for required arguments, `help <command>`, tab completion, and history
(`~/.aividio_history`). `aividio shell` forces the REPL anywhere; `AIVIDIO_NO_SHELL=1`
restores the banner-only behavior.

Reference-video production commands live under:

```bash
filmfusion production doctor
filmfusion production analyze "https://www.youtube.com/watch?v=..."
filmfusion production bootstrap "https://www.youtube.com/watch?v=..." \
  --slug my-channel --name "My Channel" --niche "my niche"
filmfusion production run channels/my-channel/config.yml \
  --topic "first topic" --caption-source stt --provider fireworks
filmfusion production batch --status active
```

`--provider` accepts `claude` (default), `openrouter`, or `fireworks` — Fireworks AI
serverless with DeepSeek V4.1 Flash by default (`FIREWORKS_API_KEY`, override via
`FIREWORKS_MODEL`). The OpenAI-compatible providers auto-expand under-length drafts
until the narration hits ~90% of the channel's word target.

Publishing remains opt-in. Channel configs should default to private and keep
`guardrails.human_review_required: true` until the output has been reviewed.

## Secrets

Never commit provider keys. Use either the legacy root names:

```
ANTHROPIC_API_KEY
DEEPGRAM_API_KEY
PEXELS_API_KEY
ELEVENLABS_API_KEY
PIXABAY_API_KEY
```

or the AIVIDIO-prefixed equivalents. The production command normalizes the
prefixed variables when it launches the root pipeline.

## Scope rule

New modules should be added only when they improve one of:

- time from topic to rendered video,
- measurable output quality,
- reliability/recoverability,
- channel differentiation,
- monetization/revenue,
- distribution and feedback measurement.

Avoid adding a second renderer, second orchestrator, second database, or second
channel model without first proving the canonical subsystem cannot support the
requirement.
