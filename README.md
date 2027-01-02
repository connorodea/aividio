# Aividio

Aividio is the AI video editing and automation application in [connorodea/aividio](https://github.com/connorodea/aividio):
topic → script → visuals → narration → synced captions → 1080×1920 MP4, through a tenant-scoped API. It also
captions uploaded talking-head videos, edits finished videos, and drives the same pipeline from a terminal app, an
MCP server, a web dashboard, and an optional conversational agent.

Product: **https://aividio.com**. A self-hosted deployment serves its own origin instead; set `VS_PUBLIC_BASE_URL`
to that origin and the Stripe return URLs (`VS_BILLING_SUCCESS_URL`, `VS_BILLING_CANCEL_URL`) follow it (see [`.env.example`](.env.example)).

Architecture map: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Changes: [CHANGELOG.md](CHANGELOG.md).

FilmFusion, Video Studio, Aividio, and related video automation work share this repository. There is one installed
application and one dependency environment. `video_studio`, `clipsmachine`, and the old `video-studio` console command
remain compatible implementation names for the same application. Related source and historical prototypes live under
`apps/` and `legacy/`; setup does not install a second application from those folders.
See [docs/MONOREPO.md](docs/MONOREPO.md) and [docs/AIVIDIO_SETUP.md](docs/AIVIDIO_SETUP.md).

## Run it

### Managed setup

On macOS, install Homebrew, clone this repository, then run:

```bash
scripts/setup-dev.sh
uv run --all-extras aividio --help
uv run --all-extras aividio doctor --media
```

Setup installs native tools from `Brewfile`, Python 3.13 and all declared extras from `uv.lock`, font assets from their
checksum manifest, and dashboard dependencies from `web/pnpm-lock.yaml`. It creates a private development `.env` only
when none exists. Existing configuration is preserved. See [setup and operation](docs/AIVIDIO_SETUP.md) for services,
optional provider credentials, and verification.

Every component below assumes you are in the repository root with a `.env` file (see Configuration).

### Docker stack

Postgres, Redis, a one-shot migration, the API (`:8080`) and the Celery worker run in Docker. This is the full backend.

```bash
scripts/setup-dev.sh
docker compose up -d --build --wait
docker compose exec api aividio create-tenant "My team"    # prints the API key once
```

`compose.yaml` services: `postgres` (127.0.0.1:55432), `redis` (127.0.0.1:56379, password from `VS_REDIS_PASSWORD`),
`migrate` (runs `alembic upgrade head` and exits), `api` (127.0.0.1:8080) and `worker`. Postgres and Redis are bound
to localhost for debugging; only the API is meant to be used. Stop with `docker compose down` (volumes are kept).

### Without Docker (host Postgres + Redis)

When Docker is unavailable, run the API and worker directly against host PostgreSQL (`127.0.0.1:55432`) and host Redis
(`127.0.0.1:6379`). Prerequisites: `uv`, `ffmpeg`, `ffprobe`, `espeak-ng`, PostgreSQL, and Redis.

```bash
cp .env.example .env
uv sync --all-extras

# Point at local host Postgres (:55432) and Redis (:6379) — .env.example defaults Redis to Compose (:56379)
export VS_DATABASE_URL="postgresql+psycopg://video:video@127.0.0.1:55432/video_studio"
export VS_REDIS_URL="redis://127.0.0.1:6379/0"
export VS_SIGNING_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
export VS_PUBLIC_BASE_URL="http://127.0.0.1:8080"

# Apply migrations (use --no-sync after `uv sync --all-extras` so optional mcp/asr extras stay installed)
uv run --no-sync alembic upgrade head

# Option A — API + separate Celery worker (use `-P threads` on macOS)
uv run --no-sync uvicorn video_studio.api:app --host 127.0.0.1 --port 8080
uv run --no-sync celery -A video_studio.worker worker --loglevel=INFO -P threads --concurrency=2

# Option B — single-process inline execution (dev and acceptance runs only; never in production)
VS_CELERY_EAGER=true uv run --no-sync uvicorn video_studio.api:app --host 127.0.0.1 --port 8080

# Provision a tenant + API key (prints JSON once with tenant_id and api_key)
uv run --no-sync video-studio create-tenant "My team" --plan pro
```

Run the end-to-end MVP acceptance harness (defaults to offline providers with `$0` paid spend even when `.env` has live
keys; starts the local stack without Docker, runs the full CLI + Studio + MCP pipeline, verifies the MP4 with `ffprobe`
and captions, and prints a PASS/FAIL table):

```bash
scripts/mvp_acceptance.sh
# Opt into paid providers only with an explicit flag and USD cap:
# MVP_LIVE=1 scripts/mvp_acceptance.sh --allow-spend --max-spend-usd 0.50
```

Full walkthrough, provider fallback rules, and troubleshooting: [docs/MVP.md](docs/MVP.md).

Optional FilmFusion effects pack (film and VHS looks, transitions, LUTs, music):

```bash
VS_EFFECTS_HOST_DIR=/path/to/pack docker compose -f compose.yaml -f compose.effects.yaml up -d --build
```

The pack is built by `scripts/effects_pack.py`; see [docs/EFFECTS.md](docs/EFFECTS.md).

### Configuration

`.env` is read by Docker Compose and by local commands (`VS_*` settings, `src/video_studio/config.py`).
Never commit it.

- **Required for the Docker stack:** `VS_REDIS_PASSWORD` (Compose refuses to start without it) and
  `VS_SIGNING_SECRET` (signs download links and seals stored tenant secrets such as Voicebox, YouTube channel and
  TikTok `platform_connections` credentials; downloads fail without it).
- **Public origin and billing URLs:** `VS_PUBLIC_BASE_URL` defaults to `http://localhost:8080` (`https://aividio.com`
  in production); when `VS_BILLING_SUCCESS_URL` and `VS_BILLING_CANCEL_URL` are unset or blank they derive from it.
- **Defaults, free and offline:** `VS_SCRIPT_PROVIDER=deterministic`, `VS_MEDIA_PROVIDER=procedural`,
  `VS_TTS_PROVIDER=espeak`.
- **Optional providers:** `VS_OPENROUTER_API_KEY` with `VS_SCRIPT_PROVIDER=openrouter`; `VS_PEXELS_API_KEY` or
  `VS_PIXABAY_API_KEY` with `VS_MEDIA_PROVIDER=pexels` or `pixabay`; `VS_REPLICATE_API_TOKEN` with
  `VS_MEDIA_PROVIDER=replicate` (`fal` uses `VS_FAL_API_KEY`); `VS_FISH_API_KEY` with `VS_TTS_PROVIDER=fish_audio`
  (Deepgram narrates when Fish fails if `VS_DEEPGRAM_API_KEY` is set; see [docs/NARRATION.md](docs/NARRATION.md));
  `VS_LLM_BASE_URL`, `VS_LLM_API_KEY`, `VS_LLM_MODEL` with `VS_SCRIPT_PROVIDER=openai_compatible`.
  Every key and its cost cap is commented in [`.env.example`](.env.example).
- **HappyWan video tools.** Set `VS_PROTOFACE_API_KEY` to generate a clip, animate frames, edit a video, or use media references through the CLI and API. [Commands and settings](docs/TOOLS.md#happywan)

Model routing:

| Role | Model | Where it runs |
|---|---|---|
| Script (default) | `anthropic/claude-haiku-5.5` (`VS_OPENROUTER_MODEL`) | OpenRouter |
| Director writer and judge | `anthropic/claude-haiku-5.5` (`VS_DIRECTOR_WRITER_MODEL`, `VS_DIRECTOR_JUDGE_MODEL`) | OpenRouter |
| Orchestrator (brief, planning) | `z-ai/glm-5.3` (`VS_ORCHESTRATOR_MODEL`) | OpenRouter |
| Conversational agent | Claude Haiku 5.5 (`agent_model` in `src/video_studio/config.py`) | Anthropic API with `VS_ANTHROPIC_API_KEY`; OpenRouter when only `VS_OPENROUTER_API_KEY` is set |

Outside Docker, `.env.example` ships `VS_REDIS_URL` with a `<VS_REDIS_PASSWORD>` placeholder on port `56379`: replace it
with your password for Compose, or set `VS_REDIS_URL=redis://127.0.0.1:6379/0` for a local host Redis without auth.
`VS_DATABASE_URL` in `.env.example` points at Postgres on `localhost:55432` (when omitted from `.env`, the code default
is `localhost:5432`, so set `VS_DATABASE_URL` explicitly if your host Postgres listens on `55432`). Always set
`VS_SIGNING_SECRET` (32+ chars) and match `VS_PUBLIC_BASE_URL` to your `uvicorn` host/port so signed download links
from `GET /v1/jobs/{id}/files` resolve cleanly.

### API

REST under `/v1`. Full reference: [docs/API.md](docs/API.md). With the stack running, the OpenAPI UI is at
`http://localhost:8080/docs`, and `GET /llms.txt` describes the API for agents. `GET /health` is liveness and
`GET /ready` is readiness.

```bash
KEY=vs_...                                                              # from create-tenant
curl -X POST localhost:8080/v1/jobs -H "Authorization: Bearer $KEY" \
     -H 'Content-Type: application/json' -d '{"topic":"How tides work"}'
curl localhost:8080/v1/jobs/<id> -H "Authorization: Bearer $KEY"       # poll until succeeded
curl localhost:8080/v1/jobs/<id>/files -H "Authorization: Bearer $KEY" # signed download links
```

Without Docker for the API (with host Postgres on `:55432` and host Redis on `:6379`, or `docker compose up -d --wait postgres redis`):

```bash
uv sync --all-extras
uv run --no-sync alembic upgrade head
uv run --no-sync uvicorn video_studio.api:app --host 127.0.0.1 --port 8080
```

### Worker

Runs queued jobs, scheduled agent work and publications (`VS_PUBLISHING_ENABLED=true`, `VS_PUBLISH_BATCH` for YouTube;
`src/video_studio/publisher.py` and `src/video_studio/tiktok.py` provide the common `Publisher` interface and TikTok
Content Posting API adapter). Compose runs it as the `worker` service, memory-capped by `VS_WORKER_MEM_LIMIT`
(default `4g`). Outside Docker, with Postgres and Redis up and migrations applied:

```bash
uv run celery -A video_studio.worker worker -Q render,fast,publish --loglevel=INFO --concurrency=2
```

On macOS, add `-P threads`: Celery's default forking pool fails there with
`ValueError: not enough values to unpack (expected 3, got 0)` and every job stays queued.

Upload transcription (captions of your own video, `video-studio caption`) needs the `asr` extra:
`uv sync --extra asr` (the Docker image includes it).

### Web app

The Next.js 16 dashboard in `web/` talks to the API server-side. It needs Node.js and pnpm 10 (`web/package.json`
pins `pnpm@10.33.1`).

```bash
cd web
pnpm install --frozen-lockfile
VS_API_URL=http://localhost:8080 pnpm dev        # http://localhost:3000
```

`VS_API_URL` defaults to `http://localhost:8080`, so it is only needed for another API address. Log in at
`/login` with an API key. Production: `pnpm build && pnpm start`. The `/agent` page needs the agent enabled (below).

### CLI

`video-studio` with no command opens the interactive full-screen app (dashboard, create, live job view, library,
batches, A/B experiments, analytics, templates, account, doctor). Screens and keys: [docs/CLI.md](docs/CLI.md).

```bash
uv run video-studio                                       # interactive app (the default)
uv run video-studio login --url http://localhost:8080     # prompts for the key (or --email for password login); saved with mode 600
uv run video-studio signup --email you@example.com        # create an account and get the Stripe checkout URL
uv run video-studio auth me --json                        # self-serve auth: me | verify-email | reset-request | reset-confirm (and `logout`)
uv run video-studio team workspace --json                 # team workspaces: workspace | workspaces | members | invites | sessions | sso
uv run video-studio account                               # plan, limits and usage (--json for raw JSON)
uv run video-studio doctor                                # check API, clock, /ready, key, latency, ffmpeg/ffprobe
uv run video-studio make "How tides work" --open          # live progress, then downloads and preview
uv run video-studio ask "How tides work"                  # talk to the agent (--once --json for headless)
uv run video-studio agent status --json                   # agent control suite: status | tools | conversations | runs | memory | schedules | alerts | costs
uv run video-studio studio projects list --json           # Studio media, transcript, text-based edits, render, clips, timeline, workflow
uv run video-studio publish-adapter status --json          # Studio publish & media compatibility adapter: projects | search | jobs | import | drive | agent | export | publish | handoff
uv run video-studio presets list --json                   # saved presets and brand kits: list | show | create | update | delete
uv run video-studio brand-kits list --json                # tenant brand kits: logo watermark, colors, custom font, intro/outro clips
uv run video-studio music-videos list --json              # beat-synced & ASR lyric-captioned music videos: capabilities | list | create | analyze | sync-lyrics | beats | lyrics | render | delete
uv run video-studio gdrive watches list --json            # Google Drive watched-folder automation (drive.file scope only): authorize-url | connections | watches | items
uv run video-studio characters list --json                # consistent characters: train once and reuse across jobs (VS-14 rigs, doodle, consented photos)
uv run video-studio photo-effects presets --json          # photo-to-effect clips from one image or character (Ken Burns, push/pull, pan, parallax, noir)
uv run video-studio channel-studio list --json            # faceless YouTube channel factory: wizard, channel brains, drift-QA episodes, batches, packaging, art
uv run video-studio colab status --json                   # owner-only Google Colab GPU compute (VS_COLAB_ENABLED, commercial open models + Blender Cycles OptiX)
uv run video-studio scripts create "How tides work"       # generate a script without starting a job
uv run video-studio public-tools catalog --json           # free public tools: script, hooks, 9:16 safe-zone, SRT/VTT converter & saved artifacts
uv run video-studio estimate "How tides work" --json      # dry-run quota, duration and cost estimate
uv run video-studio voicebox show --json                  # tenant Voicebox server: show | set | test | delete
uv run video-studio billing portal --no-input --json      # Stripe billing checkout | portal URLs
uv run video-studio version --json                        # CLI version (also: video-studio completion bash|zsh|fish)
uv run video-studio commands --json                       # machine-readable catalog of every command (--markdown --write for docs/CLI_REFERENCE.md)
uv run video-studio drafts create "How tides work"        # script drafts: create | list | show | edit | render | delete
uv run video-studio dialogues create "AI batteries"       # multi-speaker podcasts & source-cited AI news: voices | create | list | show | edit | render | delete
uv run video-studio jobs                                  # recent jobs (also: jobs list | edit | translate; batches show)
uv run video-studio scene-editor list <job_id> --json     # scene editor: list | reorder | replace | regenerate | edit | versions
uv run video-studio dlq list                              # dead-letter quarantined jobs: list | show | requeue
uv run video-studio exports create <id> --preset portrait45 --fps 60 --gif --greenscreen-captions --json  # multi-format exports: create | files (4:5, 30/60 fps, VTT, GIF, green-screen)
uv run video-studio motion-graphics templates --json        # animated text/diagram motion-graphics scenes: templates | validate | create | list | show | update | delete | preview | render | download
uv run video-studio intel trends suggest "woodworking tips" --json  # official-API trend/topic research & outliers: trends | outliers | reference | quota | youtube-key (docs/INTEL.md)
uv run video-studio longform policy --json                          # long-form 16:9 jobs (orientation & plan limits per docs/DECISIONS.md): policy | templates | validate | create | list | show | cancel | verify | download
uv run video-studio self-avatars consent-template --json      # custom avatar of yourself (recorded video + recorded consent, deletion on request): consent-template | create | list | show | update | delete | consent | media | render | renders | render-show | provenance | download | render-delete
uv run video-studio storyboard draft --title "Launch" --brief "Pocket lantern." --json  # storyboard / production timeline: create | draft | import | list | show | validate | approve | compile | render | export | delete | schema (docs/STORYBOARD.md)
uv run video-studio commissioning list                   # video concepts to review and approve (Spectanda)
uv run video-studio styles                                # video types and AI models; styles show | make-like
uv run video-studio visual-styles list --json             # per-job visual style presets & fal.ai model tiers: list | tiers | show | create | update | delete
uv run video-studio watch <id> | show <id> | cancel <id>
uv run video-studio caption talk.mp4 --style pop --open   # captions for your own video (styles: video-studio caption-styles)
uv run video-studio magic-clips list --json               # Magic Clips long-video-to-shorts: create | list | show (POST/GET /v1/clips)
uv run video-studio broll layouts --json                  # auto B-roll for uploaded footage: layouts | plan | compose | manifest
uv run video-studio uploads list                          # source/voiceover/PDF files: list | show | add | put | delete
uv run video-studio link-imports platforms --json         # owner-attested YouTube & social link imports: platforms | inspect | create | list | show | provenance | caption | delete
uv run video-studio sources url https://example.com/post --json   # multimodal sources: url | pdf | social | audio -> 9:16 MP4
uv run video-studio desktop proxy master.mov review.mp4 --host M1Desktop   # encode a review copy on the Mac desktop
uv run video-studio record                                  # record yourself with Cap and send it to FilmFusion (import: record import <file>)
uv run video-studio assets list                           # B-roll clip library: list | upload | delete
uv run video-studio media list --json                     # tenant media library (images, clips, logos, music): list | upload | show | download | render | delete
uv run video-studio creative --help                          # inspect and render native design files
uv run video-studio tools list                               # single-purpose media tools: list | show | run (docs/TOOLS.md)
uv run video-studio renders init --preset vertical -o spec.json  # declarative renders: init | schema | validate | estimate | create | show | frame
uv run video-studio ingest transform --upload-id <id> --cfr-proxy --json  # ingest media transforms (docs/DESTINATIONS.md)
uv run video-studio serve list --json                         # durable Serve asset registry: list | show | render | delete
uv run video-studio destinations list --json                  # tenant delivery destinations: list | create | show | update | delete | deliveries | delivery | retry
uv run video-studio render-templates list --json                # parameterized {{merge}} templates: list | create | show | update | delete | preview | render | batch
uv run video-studio reframe status --json                       # face-tracking 9:16 auto-reframe: status | create | list | show | verify | download
uv run video-studio transcript-cuts fillers --json              # per-language filler removal & word-deletion video cuts: fillers | show | preview | apply
uv run video-studio custom-templates list --json                # built-in + tenant custom templates with PNG preview frames: list | show | create | update | delete | preview
uv run video-studio production plan --help                  # five local agents plan a video sequence
uv run video-studio budget summary --json                   # provider budget reservations, caps, and reconciliation
uv run video-studio anim brief --job-dir DIR --topic "How a toilet flushes"   # cartoon plan stages: brief | research | cast | script | shotplan
uv run video-studio fonts list                            # tenant caption fonts: list | upload | show | delete
uv run video-studio webhooks secret show                  # webhook signing secret (create | show) and status <job_id>
uv run video-studio integrations connectors --json        # Zapier, Make & n8n connectors and REST Hook subscriptions (docs/INTEGRATIONS.md)
uv run video-studio channels list                         # channel profiles: list | show | create | edit | version | credential
uv run video-studio publications list                     # YouTube publications: list | show | create | edit | submit | approve | cancel
uv run video-studio social accounts list --channel <id>   # TikTok & Instagram Reels publishing: accounts | post (docs/PUBLICATIONS.md)
uv run video-studio post-analytics stats --json           # post analytics sync (YouTube/TikTok/Instagram) into experiments & stats: stats | show | sync | bind | list-experiment | sync-experiment
uv run video-studio youtube-analytics summary --json      # job-linked YouTube Analytics v2 ingestion, retention curves & Shorts vs long-form rollups: list | summary | job | show | ingest | definitions
uv run video-studio retention-timeline list --json        # retention at timeline events with per-format hook windows: definitions | format-specs | map | list | show | job | delete
uv run video-studio scorecard show <job_id> --json        # quality scorecard & publish gate: show | run | verdict
uv run video-studio sources list --json                   # approved web/feed research sources, claim verification & originality checks: fetch | list | show | delete | verify-claims | check-originality
uv run video-studio researched-scripts list --json        # cited researched scripts for general science/psychology topics: generate | rubric | list | show | render | delete
uv run video-studio illustrated styles --json             # 16:9 illustrated explainers: styles | style | plan | validate | character-check | contact-sheet | render | list | show
uv run video-studio director list --json                  # Agentic Director open-loop production mode: run | list | status | log | approve | download (docs/AGENTIC_DIRECTOR.md)
uv run video-studio gallery list --json                   # first-party example gallery & tenant remixes: list | show | poster | video | use | remix
uv run video-studio style-bible list                      # versioned style bibles: create | list | show | edit | use | delete
uv run video-studio film styles                           # no-voiceover animated films: styles | style-test | ideas | plan | approve | render | export (docs/FILM_WORKFLOW.md)
uv run video-studio translate languages                   # 26-language caption translation and glossaries: languages | job | glossary
uv run video-studio subtitles validate <id>               # Netflix-style subtitle QA: validate | export | optimize
uv run video-studio dub languages                         # multi-language video dubbing: languages | create | status
uv run video-studio audio capabilities --json             # audio polish: capabilities | measure | normalize | denoise | waveform | verify | download
uv run video-studio music models --json                   # commercial-licensed AI music generation: models | estimate | generate | list | show | download | save-to-library | render | delete
uv run video-studio model3d status                        # 3D modeling: status | eval | shot (Sculta + Three.js camera shots, see docs/3D.md)
uv run video-studio demo-capture run --seed 42 --json     # repeatable Playwright demo capture: fixture | script | plan-crop | run | list | show | timeline | verify | download
uv run video-studio avatars stock --json                  # talking AI avatar presenters: stock | providers | custom-* | create | list | show | update | render | disclosure | download | delete
uv run video-studio voice-studio models --json            # tenant-private voice cloning (self-only with consent), voice design, and voice changer
uv run video-studio demo                                  # end-to-end product check, PASS/FAIL table
uv run video-studio render "Why sleep matters" --out var/demo   # one job locally, no API (needs ffmpeg, espeak-ng)
```

`VS_API_URL` and `VS_API_KEY` in the environment replace `login`. `VS_CLI_RECORD=run.svg` also saves the terminal
output as an SVG.

### ClippingPro shorts

Studio can run the ClipsMachine engine from ClippingPro through its local `repurpose` command.
The engine is bundled as the `clipsmachine` package and script; install its dependencies with
`uv sync --extra clips` (faster-whisper and yt-dlp). It also needs FFmpeg. See [docs/clipsmachine](docs/clipsmachine/README.md).

```sh
video-studio repurpose episode.mp4 --engine clippingpro --count 3 --min 20 --max 60 --out shorts
```

The engine also accepts HTTP and HTTPS video URLs. By default it scores highlights locally.
For its optional LLM picker, pass `--picker llm` and configure ClipsMachine's `CLIPS_LLM_BASE_URL`
and `CLIPS_LLM_MODEL`. The engine falls back to its local scorer if the picker is unavailable.
The result folder contains 1080×1920 MP4s with burned-in captions under `clips/` and the matching
timed SRT files under `subtitles/`. Choose a fresh output root for another cut of the same source.

### Original recordings to social channels

`video-studio-creator` connects the existing Studio editing APIs to a watched recording inbox and a
Postiz publishing adapter. It prepares full videos, captioned vertical clips, transcripts, real-frame
thumbnails and metadata; each selected account has its own durable delivery receipt.

```bash
uv run video-studio-creator --config creator.json init
uv run video-studio-creator --config creator.json run recording.mp4
uv run video-studio-creator --config creator.json watch
```

Connect Studio and the publisher, then add exact destination accounts before enabling delivery.
Setup, platform requirements, TikTok creator controls, recovery and activation evidence:
[docs/CREATOR_PIPELINE.md](docs/CREATOR_PIPELINE.md).

### MCP server

`video-studio-mcp` is an MCP server over stdio: it has the video tools and the studio tools for editing media. It
listens on no port. An MCP client starts it, so the command goes in the client's configuration:

```bash
uv sync --extra mcp
VS_API_URL=http://localhost:8080 VS_API_KEY=vs_... uv run --extra mcp video-studio-mcp
```

Tool list and limits: [docs/AGENT_API.md](docs/AGENT_API.md) and [docs/VIDEO_EDITING_API.md](docs/VIDEO_EDITING_API.md).

### GraphQL

Not implemented. The HTTP API is REST (see API above). The only GraphQL mentioned in this repository is Linear's API,
in the planned sync described in [INTEGRATIONS.md](INTEGRATIONS.md).

### Conversational agent

Off by default. Turn it on in `.env`, then restart `api` and `worker`:

```bash
VS_AGENT_ENABLED=true
VS_ANTHROPIC_API_KEY=sk-ant-...
VS_AGENT_MONTHLY_BUDGET_USD=50        # one cap for the whole deployment per calendar month (UTC)
```

The agent is then available in the dashboard at `/agent` and through the agent routes. Tools, limits and schedules:
[docs/AGENT.md](docs/AGENT.md). Continuous and scheduled runs also need the worker.

### Director pipeline

The staged, gated pipeline (research, writing, judging, visuals) is opt-in. The one-shot pipeline is the default.

```bash
VS_PIPELINE=director
VS_OPENROUTER_API_KEY=sk-or-...
VS_DIRECTOR_MAX_USD_PER_JOB=1.00      # per-job cap; about $0.63-0.85 a video at the default models
```

Stages, models and gates: [docs/pipeline/PIPELINE.md](docs/pipeline/PIPELINE.md). Medical topics also get the research
guardrails when the script provider is OpenRouter (`VS_RESEARCH=auto`, see [docs/research/README.md](docs/research/README.md)).

### DaVinci Resolve

Mac only, and it needs DaVinci Resolve Studio running with external scripting enabled. These commands are read-only
probes: they report the installed scripting version and API inventory and change no project. No Resolve editing is
exposed to tenants.

```bash
uv run python -m video_studio.resolve_bridge          # JSON; exits nonzero if Resolve is unavailable
uv run python -m video_studio.resolve_api_catalog     # public scripting API inventory of the installed version
```

Details and the production-licensing caveats: [docs/RESOLVE.md](docs/RESOLVE.md).

### Tests

```bash
uv sync --all-extras
docker compose up -d --wait postgres redis            # database tests use Postgres on :55432
uv run pytest -q                                      # VS_TEST_DATABASE_URL overrides the per-checkout test database
uv run pytest -q -m live                              # opt-in: calls paid or external APIs
scripts/gate.sh                                       # the merge bar: lint, licenses, migrations, tests
scripts/gate.sh --web --docker                        # add the dashboard and a Docker render
scripts/gate.sh --post-status                         # on a clean, pushed commit: mark HEAD green on GitHub
scripts/gate.sh --remote                              # migrations and tests on Modal instead of this machine
```

No GitHub Actions run here: the gate runs locally. `--remote` (and automatic remote runs under heavy load) uses
`scripts/modal_gate.py` with `MODAL_PROFILE`, which defaults to `connorodea`. One file on Modal:
`MODAL_PROFILE=connorodea uvx --from modal==1.4.3 modal run scripts/modal_gate.py --only tests/test_update_changelog.py`.

### Deploy

Production runs on one Hetzner CAX21 server (arm64), from `deploy/server/compose.prod.yaml`, behind nginx. Bootstrap, operations,
backups and monitoring: [deploy/server/README.md](deploy/server/README.md) and [docs/OPERATIONS.md](docs/OPERATIONS.md).

Use `scripts/release.sh plan X.Y.Z` to inspect the version, source commit, dependency locks and database revision.
After review and integration, follow [Release controls](docs/RELEASES.md) to create and verify a draft release
from clean, synchronized `main`. A server update requires a separate preview and owner approval.

## Docs

- [CHANGELOG.md](CHANGELOG.md): release notes; `[Unreleased]` is regenerated by `scripts/update_changelog.py`.
- [CONTRIBUTING.md](CONTRIBUTING.md): workflow, Conventional Commits, gate, releases.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how it works and which rules the code enforces.
- [docs/MVP.md](docs/MVP.md): no-Docker local stack, provider fallback, and `scripts/mvp_acceptance.sh` end-to-end verification.
- [docs/API.md](docs/API.md): public API reference (a test fails if a route is undocumented).
- [docs/CLI.md](docs/CLI.md): the interactive terminal app.
- [docs/CLI_REFERENCE.md](docs/CLI_REFERENCE.md): auto-generated full CLI command reference (`video-studio commands --markdown --write`).
- [docs/AGENT.md](docs/AGENT.md), [docs/AGENT_API.md](docs/AGENT_API.md): the conversational agent and its API.
- [docs/VIDEO_EDITING_API.md](docs/VIDEO_EDITING_API.md): editing finished videos through the API.
- [docs/pipeline/PIPELINE.md](docs/pipeline/PIPELINE.md): the director pipeline.
- [docs/EFFECTS.md](docs/EFFECTS.md): the FilmFusion effects pack.
- [docs/CHANNELS.md](docs/CHANNELS.md), [docs/PUBLICATIONS.md](docs/PUBLICATIONS.md): channel profiles and publishing.
- [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md): Zapier, Make, and n8n automation connectors and REST Hook subscriptions.
- [docs/VOICEBOX.md](docs/VOICEBOX.md): bring-your-own Voicebox voices.
- [docs/NARRATION.md](docs/NARRATION.md): text-to-speech engines, the Fish Audio to Deepgram backup, and their settings.
- [docs/design/site-to-video.md](docs/design/site-to-video.md): design spec for Site-to-Video, a continuous video idea pipeline from a website (UPS-693).
- [docs/RESOLVE.md](docs/RESOLVE.md): the DaVinci Resolve integration.
- [docs/OPERATIONS.md](docs/OPERATIONS.md): monitoring, alerts, backup and restore, load testing.
- [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md), [docs/MEDIA_RIGHTS.md](docs/MEDIA_RIGHTS.md): security and content policy.
- [docs/P0_LICENSE_AUDIT.md](docs/P0_LICENSE_AUDIT.md): licenses, pinned upstream commits, obligations.
- [deploy/server/README.md](deploy/server/README.md): the production server.
- [tracker/status.json](tracker/status.json): task status keyed by `plan.json` IDs.


Release versions, updates and recovery: [docs/RELEASES.md](docs/RELEASES.md).
