# AIVIDIO / FilmFusion — Agent Wiki

> **Last refreshed: 2026-09-21 · reflects `be342ae` (feature/filmfusion-unified-cli)**

This repo is a **faceless YouTube production pipeline**: it reverse-engineers a
reference video into a reusable channel "bible", generates narration with an LLM,
renders voiceover with TTS, and assembles the final video over stock B-roll in
ffmpeg. Publishing is opt-in and human-gated. Around that core sits the **aividio**
application layer (Typer CLI, interactive shell, FastAPI dashboard, job queue,
persistence, SEO/content tooling).

## Page map

| Page | What it covers |
| --- | --- |
| [architecture.md](architecture.md) | Two-phase chain, file-handoff contract, channels-as-config |
| [root-pipeline.md](root-pipeline.md) | The 10 root scripts (Phase A + B) |
| [aividio-cli.md](aividio-cli.md) | Typer CLI, interactive shell, production commands |
| [aividio-web.md](aividio-web.md) | FastAPI dashboard: routes, templates, design system |
| [aividio-services.md](aividio-services.md) | scriptgen, LLM helper, TTS, media, queue/worker |
| [llm-providers.md](llm-providers.md) | claude / openrouter / fireworks + word-count enforcement |
| [data-flow.md](data-flow.md) | Reference video → published video, end to end |
| [conventions.md](conventions.md) | How we work: TDD, gates, guardrails, commits |
| [glossary.md](glossary.md) | Domain lexicon |

## First ten minutes

1. Read `CLAUDE.md` (canonical orientation, kept current).
2. Read [architecture.md](architecture.md) + [data-flow.md](data-flow.md).
3. Skim [root-pipeline.md](root-pipeline.md) — the pipeline is the product.
4. `docs/CONSOLIDATION.md` explains why root scripts + aividio coexist.

Source of truth links: `CLAUDE.md`, `docs/CONSOLIDATION.md`, `channels/*/config.yml`.
