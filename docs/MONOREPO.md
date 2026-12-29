# Monorepo layout

`aividio` is the single home for all of Connor's video and faceless-content tooling.
The Aividio product (`src/aividio`, `src/video_studio`, `web/`, `macapp/`, `services/`) stays exactly where it was. Related projects
that used to live in separate repositories were merged in under `apps/` (active) and `legacy/` (reference only),
**each with its git history**, so `git log -- apps/<name>` and `git blame` still work.

## What lives where

| Path | Came from | What it is | Stack |
|---|---|---|---|
| `src/video_studio/` ... | (this repo) | AIVIDIO: topic → script → visuals → voice → captions → 9:16 MP4, tenant API, publishing | Python, FastAPI, Celery |
| `apps/faceless-factory/` | local project, Nov 2026 | Claude-driven long-form pipeline: YouTube outlier **discovery**, reference **ingest** (download, Whisper, frames, PDF, pace stats), stick-figure **SVG doodle style**, 16:9/9:16 **assembler** | Python, ffmpeg, rsvg, Kokoro |
| `apps/youtube-automation/` | `connorodea/YoutubeAutomation-v2` | Faceless YouTube long-form pipeline: reverse-engineer references, script, Deepgram TTS, assemble, publish | Python |
| `apps/aividio-orchestrator/` | `connorodea/aividio-orchestrator` | Lanes MCP orchestration control plane for AIVIDIO work (includes the litigation guard) | Python |
| `apps/faceless-scout/` | `connorodea/faceless-scout` | Spec/README for finding performing faceless channels (no code yet; see `apps/faceless-factory/factory/discover.py`) | — |
| `apps/tiktok-intel/` | `connorodea/tiktok-intel` | TikTok trend intelligence | TypeScript, pnpm/turbo |
| `apps/reelwire/` | `connorodea/reelwire` | News-to-reels generator | TypeScript |
| `apps/facelessig/` | `connorodea/facelessig` | Instagram quote/motivational image CLI | Python |
| `apps/faceless-ig-pipeline/` | `connorodea/Faceless-ig-pipeline` | Source-grounded faceless Instagram pipeline | Python |
| `apps/screenrec-studio/` | `connorodea/screenrec-studio` | macOS screen recorder | Swift |
| `apps/piq-studio-suite/` | `connorodea/piq-studio-suite` | Dual-channel studio suite (Power In Question, 6ixInsider) | Python |
| `legacy/aividio/` | `connorodea/aividio` | Earlier AIVIDIO platform (superseded by `src/video_studio`) | Python, Next.js |
| `legacy/ai-faceless-yt/` | `connorodea/ai-faceless-yt` | First faceless-YouTube CLI prototype | Python |
| `legacy/filmfusion-v0/` | `connorodea/FilmFusion` (earlier) | FilmFusion v0 prototype | TypeScript |

## Rules

- **The quality gate (`scripts/gate.sh`) covers only the AIVIDIO product.** It lints `src tests migrations scripts`,
  and pytest's `testpaths` is `tests`. `apps/*` and `legacy/*` keep their own tooling and are not part of the merge bar.
  Bringing an app under the gate (or moving its code into `src/video_studio`) is a separate, tracked task.
- `legacy/` is read-only reference. Do not import from it (see AGENTS.md: "FilmFusion v0 ... is not to be imported").
- Code moving from `apps/` into `src/video_studio` must meet AGENTS.md in full: a plan.json task, tests, tenant isolation,
  license audit, and a playable MP4 as evidence for video changes.
- No GitHub Actions: workflow files from imported repos were removed during the import.

## How the import was done (for the record)

For each source repository:
1. Cloned the `main` branch only (no tags). Other branches remain in the original repository, which is archived.
2. `git filter-repo --invert-paths --path-glob '.github/workflows/*'` dropped GitHub Actions workflows.
3. `git filter-repo --to-subdirectory-filter <path>` moved the whole history into its folder.
4. `gitleaks git` scanned the rewritten history: **0 findings in every import.**
5. Merged into this branch with `git merge --allow-unrelated-histories --no-ff`, one merge commit per repository.

Repository-specific notes:
- **YoutubeAutomation-v2**: its `apps/ai-faceless-yt`, `apps/aividio-orchestrator` and `apps/faceless-scout` folders were
  byte-identical copies of those standalone repositories, so they were dropped and the standalone repositories were imported
  with their full history instead. Its `vendor/` folder (two third-party forks, `claude-faceless-shorts-creator` and
  `youtube-automation-agent`, 140 MB incl. demo MP4s) was dropped: it is upstream code available from its own repositories.
  `YoutubeAutomation` (v1) is the same tree with older history and was not imported.
- **aividio** and **tiktok-intel**: commit authorship and one `pyproject.toml` author field were corrected from a former
  employer email to `connor@upscaledinc.com` in the source repositories before import (original histories are preserved in
  offline backup bundles). Two values flagged as possible secrets in aividio's history were replaced with `***REMOVED-SECRET***`.
- **faceless-factory**: committed from the local project. Downloaded reference videos, model weights, renders and other
  third-party media are git-ignored and were not committed.

## Open follow-ups

- `apps/youtube-automation/assets/` (fonts, music, overlays, sfx; ~12 MB) needs a license audit before any of it ships in
  a rendered product (AGENTS.md: no unlicensed assets).
- Most apps have no LICENSE file (`facelessig` and `reelwire` are MIT). They are private-repo code owned by Connor O'Dea.
- Duplicated capabilities to converge into `src/video_studio`, roughly in order:
  YouTube outlier discovery (`apps/faceless-factory/factory/discover.py`) → `video_studio.intel` providers (VS-09-011 protocols);
  reference ingest/PDF (`apps/faceless-factory/factory/ingest.py`) → VS-15-001 `intel profile`;
  doodle SVG style + 16:9 assembler → VS-15-002 / VS-15-003.


## Canonical destination (owner clarification, 2026-12-20)

The destination is `connorodea/aividio`, with a real local checkout at `~/Developer/aividio`. Earlier reverse-direction
plans that made `video-studio` the destination are superseded. The earlier app and the current Studio implementation
now share one distribution and environment; the editing backend retains its `video_studio` module namespace for
compatibility. Use `aividio`, `aividio-mcp`, and `aividio-creator` for new integrations.

Additional AI-video/YouTube automation prototypes are source-preserved under `legacy/automation-prototypes/` with
per-source revisions and import manifests. They are not installed as competing applications. Exact source histories,
large reference media, old environments, and uncommitted working files are retained in the G-Drive archive. Importing
source does not assert that an old prototype has passed the current product gate or that all its draft changes were
accepted. Native caption, brand, enhancement, narration, media and audio features use the one current implementation.

See [Aividio setup](AIVIDIO_SETUP.md) for the managed installation and the archive/source boundaries.

## Vidmation compatibility

`vidmation` is a compatibility command for the same installed Aividio CLI. It uses Aividio's parser,
API, account settings, managed environment and release version. Use `aividio --help` for current commands;
historical Vidmation command arguments are not a second supported pipeline.

The retired Vidmation revision `a2dc354823602d66a31767cddf4db9bd700b63a6` contains 233 source files.
232 are byte-identical to the already preserved `legacy/aividio/src/vidmation/` source. The remaining
historical web entry point and the file-by-file provenance map are in `legacy/automation-prototypes/vidmation/`.
Its original Git history and dirty checkout remain in the private G-Drive archive. This reference source
is not imported by the active runtime. Existing Aividio caption, brand, audio, media, enhancement,
generation and agent commands provide the current implementations.


## Cutroom source preservation

The former `connorodea/cutroom` Studio editor is preserved under `legacy/automation-prototypes/cutroom/` at its
committed `feat/studio-editor` revision. It is historical reference source, not a second installed editor or an
accepted native feature. Its complete Git refs and the original dirty checkout, including the uncommitted macOS
camera companion, are retained privately in the same G-Drive archive. `AIVIDIO-IMPORT.json` identifies the exact
revision and excluded media. The active Aividio runtime, dependencies, and release gate are unchanged.
