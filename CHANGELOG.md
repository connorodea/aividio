# Changelog

All notable changes to AIVIDIO (the `video-studio` package) are documented here.

The format follows [Keep a Changelog 1.1](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Released sections are written from the release
tags (`git log <previous tag>..<tag>`); each entry keeps its PR number and UPS id. The `[Unreleased]` section is
regenerated from `origin/main` by `python scripts/update_changelog.py`, which the merger runs after each merge.

## [Unreleased]

### Aividio 0.7.0 candidate

- Consolidate the current editing application and historical video automation sources into `connorodea/aividio`.
- Add the canonical `aividio` command, a locked uv/pnpm setup and account-free local media checks.
- Show live agent action status, elapsed time, action counts, safe approval choices and session resume guidance.
- Bind releases to source revisions, dependency locks, database revisions and verified artifacts in the same repo.
- Separate release publication from production deployment; retain versioned images/compose files and block unsafe
  database rollback. This is a release candidate until the integrated commit is tagged and published.

### Added

- illustrate: bundle the doodle SVG kit and validate scene fragments before composition (VS-15-002)
- render: add eased still-image camera motions and template-defined director canvases (VS-15-002)
- illustrate: add opt-in doodle media from pre-written SVG scenes with bounded Chromium capture and job-local PNG caching (VS-15-002)
- illustrate: add an episode doodle character sheet and enforce its component and styling rules offline (VS-15-002)
- tts: Deepgram voice as the backup when Fish Audio fails (#224)
- scout: faceless niche scout, slice 1 (UPS-692) (#223)
- record: record yourself with Cap and send it to FilmFusion (no Cap code copied) (#222)
- scenes: detect scene cuts in uploaded footage with ffmpeg (UPS-680) (#220)
- beats: snap cuts to the music beat with numpy and ffmpeg (UPS-680) (#219)
- graphics: chart agent writes validated scenes for the renderer (UPS-682) (#218)
- cli: route unquoted sentences to the agent (UPS-695) (#217)
- graphics: deterministic headless WebGL/D3 scene renderer to MP4 (UPS-681) (#208)
- cli: one sentence starts the agent; it reports your video plainly (UPS-695) (#216)
- commissioning: Spectanda commissioning state machine, store, API and CLI (UPS-691) (#215)
- catalog: models and video types catalog with make-like prompts (UPS-696) (#213)
- quotas: per-plan LLM budget for scripts and research (UPS-694) (#211)
- resolve: finish an exported timeline in Resolve Studio and render MP4 (UPS-680) (#205)
- metadata: transcript-grounded tags and chapters (UPS-684) (#204)
- graphql: GraphQL over the REST API (jobs, agent runs, assets, channels, usage) (UPS-668) (#203)
- config: refuse to start in production with unsafe settings (UPS-694) (#207)
- api: list, create, revoke and rotate API keys (UPS-665) (#199)
- llm: Haiku 5.5 for every agent, GLM 5.3 orchestrator, via OpenRouter (UPS-686) (#197)
- config: aividio.com as the product domain in examples and derived billing URLs (UPS-677) (#195)
- publish: TikTok publisher behind a common Publisher interface (UPS-683) (#196)
- cli: drafts, uploads, assets, webhooks, account, doctor, channels and shared helpers (UPS-667) (#193)
- studio: agent video-editing API, MCP tools, and audio/timeline engine (#134) (UPS-646)
- agent: cover the API edit surface and verify route parity (#130) (UPS-673)
- agent: show video outcome checks on the agent dashboard (#129) (UPS-673)
- agent: check finished videos against outcome briefs with bounded revisions (#128) (UPS-673)
- agent: follow a run on the dashboard with Stop and steer (#127) (UPS-673)
- captions: add card, banner, bold, and slide hook templates (#168) (UPS-673)
- agent: add session event stream, background runs, interrupt, and steer (#166) (UPS-673)
- reframe: support 9:16, 4:5, 1:1, 16:9, and original aspect reframing (#167) (UPS-673)
- captions: add smooth, linear, expo, crash, pulse, and drift zoom styles (#155) (UPS-673)
- presets: add tenant presets and brand kits for job creation (#164) (UPS-673)
- captions: separate bad-take removal from filler-word removal (#152) (UPS-673)
- captions: add natural, fast, and extra_fast silence pace presets (#142) (UPS-673)
- clips: add Magic Clips transcript window scoring and /v1/clips/suggest (#138) (UPS-673)
- web: add automation empty-state experience and schedule focus restore (#181) (UPS-673)
- tts: integrate Fish Audio TTS provider and safety checks (#177) (UPS-673)
- cli: expose installed package version (#182) (UPS-673)
- voice-agent: add Fish Audio WhatsApp & LiveKit Studio Agent with zero-click local preview (#190)
- web: Gemini Studio redesign, dev CSP, and nav/poster race fixes (UPS-647, UPS-648, UPS-653) (#189)
- resolve: add DaVinci Resolve bridge, durable journal, and headless runner (UPS-642) (#188)
- transcript: download transcript.json with speakers and turns, and captions.vtt (D1) (#169)
- diarize: label speakers from the audio and write speakers.json (D1) (#141)
- assets: upload, list and delete B-roll library clips over the API and MCP (D7) (#161)
- api: export rate-limit tier for renders, edits, translations and batches (S22) (#162)
- agent: per-account memory the agent reads across conversations (VS-13-009) (#163)
- agent: per-tool permission modes; asks pause the run (VS-13-008) (#159)
- broll: place B-roll cutaways by hand with broll_manual (S12) (#160)
- assets: tenant asset library searched before stock for B-roll (D7) (#158)
- captions: add eight named caption looks, 22 in total (S1) (#150)
- pilot: OPERATOR DAILY pilot package with independent output checks (VS-12-004) (#157)
- agent: schedules on the dashboard (VS-13-007) (#156)
- sdk: Client.wait and a runnable caption example (D11) (#139)
- publications: durable publication records with approval, claims and reconciliation (VS-12-003) (#98)
- broll: insert transcript-matched stock B-roll into captioned uploads (#137)
- agent: cost view, traces and reconciliation (VS-13-006) (#149)
- broll: plan transcript-matched B-roll slots and compose six layouts with ffmpeg (#136)
- channels: versioned tenant channel profiles snapshotted into jobs (VS-12-002) (#97)
- captions: write WebVTT next to SRT for every captioned job (D4) (#144)
- captions: translate a finished video's captions as a new job (VS-07-006) (#131)
- agent: continuous schedules and owner alerts, off by default (VS-13-005) (#121)
- agent: schedules in the API and the worker, off by default (VS-13-004) (#120)
- agent: dashboard chat screen and run history (VS-13-003) (#106)
- agent: remaining tools, per-conversation grants and an audit log (VS-13-002) (#105)
- agent: conversational agent core, off by default (VS-13-001) (#104)
- agents: job webhooks, MCP server and llms.txt (VS-07-009) (#103)
- drafts: review and edit the script before rendering (VS-07-007) (#102)
- voice: Voicebox on this computer via browser relay (VS-11-006) (#90)
- effects: scene transitions and effects on every template, per-job transition/effects (#86)
- visuals: per-job visuals choice ai | stock (VS-11-008) (#94)
- captions: caption style pack, tenant fonts and per-job caption_style (#87)
- voice: per-template voices and bring-your-own voiceover uploads (VS-11-004) (#85)
- ux: one create path with own-script mode, actionable job errors, download-then-delete prompt (#88)
- voice: bring-your-own Voicebox voices with SSRF-guarded client (#84)
- metadata: metadata.json and cover.jpg for every finished job (#83)
- voice: per-job Kokoro voice and speed with voices API and previews (#82)
- script: scenes, [visual notes] and <break> pauses in user scripts (#81)
- moneyprinter: custom scripts, Pixabay footage, OpenAI-compatible LLMs (#79)

### Changed

- gate: install git in the Modal gate image (UPS-688) (#200)
- gate: run migrations and tests on Modal under load (D6) (#171)
- Fix FFmpeg transitions and improve settings navigation (#185)

### Fixed

- resolve: real jobs reach Resolve; ffmpeg stays the fallback (UPS-680) (#225)
- graphics: chart agent refuses comma-only CSV, checks each number, rejects duplicate labels (UPS-682) (#221)
- worker: kill a silent ffmpeg at the deadline and keep scheduler loops alive (UPS-694) (#212)
- deploy: nginx body limit matches the API upload limits (UPS-694) (#206)
- billing: apply Stripe events once and in order (UPS-663) (#202)
- jobs: cap re-queues for a job that keeps killing its worker (UPS-664) (#192)
- web: trap focus, mark background inert, and allow scrolling in mobile nav (#179) (UPS-673)
- jobs: fail cleanly when job setup raises before pipeline execution (#174) (UPS-673)
- observability: redact logged secrets and exclude dev paths from sdist (#173) (UPS-673)
- director: bind timing caches to their inputs (#175) (UPS-673)
- captions: bound caption timeout test clock and isolate modal_gate shards (#147) (UPS-673)
- telemetry: isolate per-job Sentry scope with ExitStack (UPS-658) (#187)
- menu: serialize JobDetailScreen polling and guard unmounted DOM queries (UPS-657) (#186)
- api: refuse overload with 503 so the API cannot stall (#112)
- gate: run the alembic check against a real gate database (#148)
- youtube: read next_chunk() as Google's (status, body) and classify upload failures (#96)
- tts: write espeak audio through a short temp path; settle menu tests on cancelled polls (#135)
- agent: write the off reason as a full sentence (#132)
- web: read the saved Voicebox address with useSyncExternalStore (#115)
- jobs: send a new message for queued jobs whose message was lost (#113)
- captions: give the first Whisper download its own limit (#114)
- api: refuse a blank batch name (#118)
- docs: state the real API version and format the webhook example (#117)
- web: answer 404 on the first load of an unknown job page (#119)
- config: clear errors for a bad database URL or data directory (#116)
- db: run every database session in UTC (#108)
- netguard: refuse IPv6 forms of internal IPv4 addresses (#110)
- api: answer NaN, Infinity and NUL bytes with 422, not 500 (#109)
- metrics: refuse /metrics when no token is configured (#111)
- docker: exclude .venv and .env at any depth from the build context (#100)
- web: pin pnpm 10.33.1 so the Docker image builds again (#95)
- captions: pad short audio with silence; refuse mislabelled files at upload complete (#89)

### Security

- web: Chrome e2e suite passes: caption preview stills, aligner, SEC-9 expectation (UPS-697) (#226)
- security: never echo submitted values in 422 and 502 errors (UPS-662) (#201)
- render: studio jobs use render.cpu_limits after the SEC-10 rename (UPS-673) (#194)
- security: guard stock and AI media before ffmpeg renders it (SEC-10) (#191)
- security: validate tenant-supplied media before ffmpeg reads it (SEC-1, SEC-2) (#172)
- openapi: bearer security scheme, tags and 401/429 responses (D11) (#145)

### Docs

- design: Site-to-Video idea pipeline from a website (UPS-693) (#210)
- running CHANGELOG and a README for every component (UPS-688) (#198)
- config: .env.example lists every setting, enforced by a test (UPS-694) (#209)
- api: document the concurrency-limit 429 and fix the walkthrough download key (#92)

## [0.5.1] - 2026-10-27

### Added

- media: Replicate provider for AI images and image-to-video (#77)

## [0.5.0] - 2026-10-26

### Added

- pipeline: staged, gated director pipeline for topic videos (#75)
- research: research stage and fact-checked scripts for medical topics (#70)

### Fixed

- research: an uncited hook or sign-off may not state an effect (#74)
- research: drop fact-sheet claims whose numbers are not in their sources (#73)
- render: give ffmpeg's CPU cap every core for the wall timeout (#72)
- prod: install speech recognition in the image; update stale e2e count (#71)

## [0.4.0] - 2026-10-24

### Added

- captions: upload a talking-head video, get an animated-caption short (#67)
- effects: FilmFusion 2024 effects pack, per-job effects and three new templates (#66)

### Docs

- competitive: map Submagic and Revid features and plan parity backlog (#65)

## [0.3.3] - 2026-10-24

### Added

- web: redesign dashboard as a creator app (#63)
- cli: interactive full-screen app (Textual) as the default command
- cli: add GET /v1/account and client methods the interactive app needs

### Fixed

- cli: Save & test works against servers without /v1/account

### Docs

- cli: CLI.md for every screen and key, real-server tour script and screenshots
- status: audit and summary of the 2026-10-22/23 production work

## [0.3.2] - 2026-10-22

### Fixed

- ops: gate installs every extra; live e2e render timeout is configurable; 0.3.2
- ops: blackbox exporter runs as nobody (already live on the server)
- coverage: fix the bugs the coverage push found
- ops: second-audit follow-ups: tmp leak, fail2ban, memory, healthchecks

## [0.3.1] - 2026-10-22

### Fixed

- web: logged-out and logout redirects use the public origin

## [0.3.0] - 2026-10-22

### Added

- retention: delete a job's video from the server after the user confirms download
- ops: least-privilege containers and shared request-id access logs

### Fixed

- audit: remediate the adversarial production audit

## [0.2.0] - 2026-10-22

### Added

- ops: monitoring, alerting, telemetry, verified backups, hardening, Kokoro in image
- deploy: production server, Mac app and one-command release
- media: fal.ai AI images and video clips with a per-job cost cap
- web: show and preselect the recommended template
- api: template "auto" resolves to the tenant's recommendation
- recommend: template recommendations from A/B experiment results
- web: export buttons on job page and a stats page
- experiments: A/B test templates on one topic with significance testing
- billing: Stripe checkout, customer portal and signed webhooks
- youtube: publish finished videos as YouTube Shorts or regular videos
- quotas: enforce each plan's maximum video length
- repurpose: cut the best vertical clips out of a long video
- export: re-render a finished video as vertical, square or landscape
- analytics: per-tenant usage analytics API and CLI stats
- web: caption editor on the job page
- ratelimit: per-API-key token-bucket rate limits
- hardening: Redis password and ffmpeg resource caps
- edits: edit captions of a finished video and re-render as a child job
- align: word-level caption timing with faster-whisper
- alerting: Prometheus scrape config, six alert rules and an ops runbook
- clips: find the best short clips in a long transcript
- tts: Kokoro-82M voice via a process-isolated sidecar
- web: template picker in the create-job form
- batches: batch campaigns with plan-aware scheduling and a live CLI table
- templates: four video templates selectable per job via API and CLI
- observability: JSON logs, request ids, Prometheus metrics, audit events
- ops: verified backup and restore scripts for the compose deployment
- web: Next.js dashboard with login, live jobs table, job page and player
- license: automated dependency license gate in scripts/gate.sh
- storage: optional S3-compatible storage with presigned downloads
- quotas: enforce plan limits on job creation with 429 + Retry-After
- cli: end-to-end CLI with live progress, storyboard and a demo check
- quotas: plan limits, billing periods and admission decisions (not yet wired)
- media: Pexels stock-video provider with provenance, plus video-clip render tests
- pipeline: topic-to-MP4 vertical slice with API, queue and tenant isolation
- P1: FastAPI app, PostgreSQL schema, Celery job queue, Docker Compose

### Changed

- billing: Stripe CLI setup script for test-mode plan prices

### Fixed

- ops: nginx rate-limit rejections carry Retry-After and a JSON body
- web: handle an unreachable API on the stats page and job form
- billing: stripe_setup refuses live mode and survives archived prices
- api: fail stranded jobs on enqueue errors; idempotency checks template
- e2e: recover jobs after worker crashes; 503 on database outages; edge-case suite
- render: single-threaded still/audio decoders; raise worker pids limit

### Security

- security: STRIDE threat model and media rights policy

### Docs

- decisions: record test-mode plan prices
- api: public API reference with a sync test
- audit: license audit from primary sources; README and architecture match the code
- P1-P2: Video generation pipeline, tests, and development tooling
- P0: license audit, architecture specification, and canonical schema

[Unreleased]: https://github.com/connorodea/video-studio/compare/v0.5.1...HEAD
[0.5.1]: https://github.com/connorodea/video-studio/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/connorodea/video-studio/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/connorodea/video-studio/compare/v0.3.3...v0.4.0
[0.3.3]: https://github.com/connorodea/video-studio/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/connorodea/video-studio/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/connorodea/video-studio/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/connorodea/video-studio/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/connorodea/video-studio/releases/tag/v0.2.0
