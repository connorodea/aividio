# Video Studio / AIVIDIO Comprehensive Audit (2026-12-12)

**Date:** 2026-12-12  
**Repository:** `connorodea/video-studio`  
**Audit Branch:** `docs/improvement-plans` (base `origin/main` @ `7eb39a6`, which includes `#374` MCP parity and `#375` uniform error envelope)  
**Author:** `improvement-audit` lane (`agy-improvement-audit`)  
**Companion Artifacts:**
- Structured improvement tasks: `.claude/improvement-plans/*.json` (32 proposed tasks) and `.claude/improvement-plans/index.json`
- Reused lane inputs:
  - `/Volumes/GDriveODEA/lanes/video-studio-cli-loop-24h/converge-review.md`
  - `/Volumes/GDriveODEA/lanes/video-studio-cli-loop-24h/parity-research/PARITY.md`
  - `/Volumes/GDriveODEA/lanes/video-studio-cli-loop-24h/review-p0.md`
  - `/Volumes/GDriveODEA/lanes/video-studio-cli-loop-24h/review-signup.md`
  - `/Volumes/GDriveODEA/lanes/video-studio-cli-loop-24h/STATE.md` & `OPEN_TASKS.md`

---

## 1. Executive Summary

`connorodea/video-studio` (`AIVIDIO` / `studio.aividio.com`) has grown rapidly into an ambitious **85,080 LOC** Python backend/CLI/MCP platform with **209 FastAPI routes**, **139 MCP tools**, **321 pytest files (3,784 test functions / 6,200+ parametrized cases)**, and **25+ active pushed feature branches** adding 100k+ lines of parallel capabilities.

The core product architecture is strong — canonical `Timeline`, PostgreSQL-backed `Job` state machine with Celery `acks_late`, sandboxed headless Chromium graphics renderer (`graphics/render.py`), uniform error envelope (`#375`), path-hardened MCP server (`#374`), and production Docker hardening (`read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`). However, parallel velocity has accumulated **high-severity security, reliability, merge-collision, test-throughput, and architectural-duplication debt** that will slow down or break the push to a production launch if left unaddressed:

1. **235 open GitHub Dependabot alerts (17 critical, 104 high):** **194 alerts (82.6%) and 16 of 17 criticals** come entirely from abandoned `legacy/filmfusion-v0/` manifests. The remaining **41 active alerts** condense to just **6 packages** (`filelock`, `pyasn1`, `oauthlib`, `opentelemetry-api` in `uv.lock`; `cross-spawn`, `minimatch` in `web/pnpm-lock.yaml`).
2. **Security gaps on `main` and active branches:** Fail-open webhook signature verification in `src/video_studio/fish_agent_api.py:409-421` when `VS_FISH_WEBHOOK_SECRET` is unset; no automated AST/OpenAPI route-auth test guaranteeing every `/v1/*` route checks `TenantId` or is allowlisted; 11 thread-unsafe `preexec_fn=cpu_limits(...)` subprocess sites; wide `--forwarded-allow-ips *` in `deploy/server/compose.prod.yaml:86`; unthrottled per-tenant 300s subprocess bursts on `feat/sculta-3d` `model3d_api.py`.
3. **Reliability & merge collisions:** **4 pushed branches simultaneously declare `down_revision = "studio_named_compositions_01"`** (`signup_paywall_01`, `budget_recovery_01`, `film_director_manifest_01`, `job_events_webhooks_01`), guaranteeing Alembic multi-head failures on merge; `Idempotency-Key` is missing on `POST /v1/batches`, `/v1/experiments`, `/v1/jobs/{id}/edits`, and `/v1/jobs/{id}/exports`; all Celery tasks share one queue (long renders starve `publish_due` and `agent_occurrence`), and `JobDeferred` retries infinitely (`max_retries=None` at `worker.py:193`).
4. **80-minute local gate & flaky load tests:** `scripts/gate.sh` runs all 6,200+ tests serially in one process (`uv run pytest -q` at line 62), fails to isolate `.env` (causing 13 spurious failures when live provider keys leak in), hardcodes `DOCKER_CONTEXT=orbstack`, and silently escalates to Modal under load despite the `VS_GATE_REMOTE=0` owner rule. `tests/test_cli_desktop.py:320-353` times out under CPU load because `--timeout 4` expires during cold Python import + `ffprobe` before the fake SSH peer starts.
5. **Architectural duplication & god-file conflict hotspots:** Two animation packages (`src/video_studio/anim/` on `main` vs `src/video_studio/animation/` on `feat/unify-animationunlimited`, plus external subprocess adapter `studio/animation.py`); unreworked duplicates across `tools-{audio,enhance,generative}` and `motion-{librosa,lemo-styles,pixelfx,manim}`; 17 MB `NotoSansCJKsc-Bold.otf` binary committed into git on `feat/localize-dub`; monolithic god files (`api.py` 2,232 LOC, `cli.py` 2,117 LOC, `mcp_server.py` 1,776 LOC) generating 6–9 branch merge conflicts per wave.
6. **Competitive parity & future reusable software:** Against Remotion, Shotstack, and Descript (`PARITY.md`), the highest-leverage product gaps not already tracked in `plan.json` are a MIT-licensed TS/JSX code-first composition SDK (`@aividio/sdk`), parallel Chromium chunk rendering, `RenderSpec` v2 transforms/templates/inline providers, and Ingest/Serve/Destinations. Four internal building blocks (`local-gate`, `agent-lane-kit`, `agent-cli-kit`, `provider-budget-ledger`) are mature enough to extract as reusable packages for future projects.

---

## 2. Scope, Methodology & What Was Measured vs. Not Measured

### Branches Inspected (Static Inspection + Git Diffs vs `origin/main` `7eb39a6`)

| Branch | Head SHA | Commits Ahead | Diff Size vs `origin/main` | Current Status / Notes |
|---|---|---:|---|---|
| `origin/main` | `7eb39a6` | 0 | baseline | Includes `#374` (MCP parity) and `#375` (error envelope) |
| `origin/feat/cli-wave1-integration` | `dc13673` | +26 | 64 files, +23,338 / −588 | Unified Wave-1 CLI parity + `POST /v1/jobs/estimate` |
| `origin/feat/cli-whop-style` | `3af4a67` | +26 | 65 files, +25,541 / −611 | Whop-style CLI help, clack rails, `--format jsonl`, `--llms` |
| `origin/feat/backend-job-events` | `9a34f03` | +1 | 13 files, +2,068 / −73 | SSE `/v1/jobs/{id}/events` + `job.stage` webhooks + migration |
| `origin/feat/cli-job-events` | `82bf83f` | +4 | 19 files, +3,045 / −89 | CLI SSE `jobs events` & watch fallback (post-fix) |
| `origin/feat/backend-timeline-render` | `a3ef191` | +2 | 17 files, +3,862 / −26 | Declarative `RenderSpec` v1 API + FFmpeg compositor |
| `origin/feat/cli-renders` | `136fd70` | +3 | 25 files, +5,181 / −28 | `video-studio renders` CLI + MCP tools |
| `origin/feat/vs14-005-voice-timing` | `99fbe08` | +2 | 15 files, +3,215 / −41 | `anim` voice/timing/bind/validate + P1/P2 cold-review fixes |
| `origin/feat/p0-budget-recovery` | `b167df6` | +3 | 30 files, +3,840 / −98 | Persistent DB budget reservations + crash recovery (post-P1 fixes) |
| `origin/feat/sculta-3d` | `84ed493` | +5 | 23 files, +3,096 / −5 | External Sculta 3D + Three.js camera shots (post-P1 fixes) |
| `origin/feat/localize-dub` | `7700b6b` | +1 | 34 files, +5,511 / −80 | Subtitle QA, CJK/RTL shaping, glossary, dubbing (**+17 MB OTF**) |
| `origin/feat/signup-paywall` | `7cd87af` | +4 | 43 files, +4,561 / −178 | Email auth, Stripe test mode, 402 paywall (post-security fixes) |
| `origin/feat/domain-aividio` | `93c7950` | +3 | 24 files, +632 / −58 | `studio.aividio.com` migration + 301 nginx + cutover runbook |
| `origin/feat/film-director` | `86cc732` | +3 | 37 files, +7,533 / −8 | Reworked onto `ChannelProfileVersion`, DB manifest, commissioning, `graphics.render` |
| `origin/feat/tools-ffmpeg` | `e2149bc` | +2 | 23 files, +3,324 / −13 | Reworked onto `storage.sign`, `studio/jobs.py`, `render._ffmpeg` |
| `origin/feat/tools-image` | `c79df35` | +1 | 6 files, +2,175 | Pure-CPU Pillow/NumPy tools |
| `origin/feat/tools-segment` | `6b45c84` | +1 | 9 files, +2,725 | Hosted fal/Replicate + optional `rembg` segmentation |
| `origin/feat/tools-enhance` | `8d25696` | +1 | 7 files, +2,750 | Upscale/depth/pose/denoise (unreworked overlap with `audio_polish`) |
| `origin/feat/tools-audio` | `bf212f7` | +1 | 7 files, +3,017 | Audio tools (unreworked overlaps: `align.py`, `audio_polish`, SFX) |
| `origin/feat/tools-generative` | `893bb5b` | +1 | 7 files, +2,751 | Generative tools (unreworked duplicate pricing table) |
| `origin/feat/motion-librosa` | `f546db1` | +1 | 27 files, +2,799 / −14 | Beat-synced motion (unreworked duplicate ffmpeg + `MotionEngine`) |
| `origin/feat/motion-lemo-styles` | `019b674` | +1 | 14 files, +3,085 | 12 MIT HTML/JS templates (unreworked `MotionEngine` wrapper) |
| `origin/feat/motion-pixelfx` | `8ff282c` | +1 | 52 files, +8,148 | ~40 vendored MIT pixel JS files (unreworked `MotionEngine` wrapper) |
| `origin/feat/motion-manim` | `414c870` | +1 | 16 files, +2,731 | Subprocess Manim renderer (recommended DROP/park) |
| `origin/feat/unify-animationunlimited` | `2e72268` | +78 | 142 files, +17,213 / −12 | Second `src/video_studio/animation/` stack + OpenToonz Docker |
| `origin/feat/mvp-acceptance` | `79ee20f` | +26 | 65 files, +24,459 / −607 | No-Docker MVP harness (un-gated live spend; bundles Wave 1 CLI) |

### What Was Measured Directly
- **GitHub Dependabot API:** Live paginated query (`env -u GITHUB_TOKEN gh api 'repos/connorodea/video-studio/dependabot/alerts?state=open&per_page=100' --paginate`) returning all **235 open alerts** with exact severities, CVEs, manifests, and patched versions.
- **AST Security & Route Audit:** Parsed all `.py` files under `src/video_studio/` on `main` (`7eb39a6`): **209 FastAPI routes**, **17 routes without `TenantId`/auth dependency** (each individually inspected).
- **Static Dangerous-Call & Subprocess Scan:** Grepped `src/video_studio/` for `shell=True`, `os.system`, `eval`, `exec`, `pickle.load`, `yaml.load`, `preexec_fn`, `httpx.*`, `netguard`, `Idempotency-Key`.
- **Migration Graph Audit:** Inspected `migrations/versions/` on `main` and across all pushed branches for `down_revision` collisions.
- **Codebase & Test Inventory:** Exact LOC counts (`wc -l`), test file/function counts (`321` files, `3,784` `def test_`), and module-to-test cross-reference scan (`292` source modules, `39` unreferenced by name in `tests/`).
- **Direct Code Reads:** `AGENTS.md`, `CONTRIBUTING.md`, `plan.json` (all 122 tasks), `docs/API.md`, `docs/AGENT_API.md`, `docs/ERRORS.md`, `docs/OPERATIONS.md`, `src/video_studio/llms.py`, `src/video_studio/worker.py`, `src/video_studio/telemetry.py`, `src/video_studio/fish_agent_api.py`, `src/video_studio/fish_agent.py`, `src/video_studio/config.py`, `src/video_studio/jobs.py`, `src/video_studio/db.py`, `src/video_studio/studio/animation.py`, `src/video_studio/graphics/capture.mjs`, `scripts/gate.sh`, `scripts/gate_shards.py`, `scripts/release.sh`, `tests/test_cli_desktop.py`, `deploy/server/compose.prod.yaml`, `deploy/server/vs-deploy.sh`.

### What Was NOT Measured (Explicit Limits)
- **No full pytest / `scripts/gate.sh` execution in this lane:** This audit lane is docs/plans-only and ran read-only against the codebase while other lanes were gating on the same host (load ~85). Exact runtime breakdown per test file was inferred from static inspection (`tests/test_cli_desktop.py`, `scripts/gate.sh`, `STATE.md` logs) rather than `pytest --durations=50`.
- **No live production SSH/VPS inspection:** `HetznerVS` (`167.233.172.188`), live Nginx snippets (`/etc/nginx/snippets/vs-security.conf`), live Stripe configuration, and GoDaddy DNS records were not touched or probed.
- **No live line-coverage (`pytest --cov`) run:** The 39-module test gap list is a static module-reference audit (some API modules are indirectly hit via `api.py` integration tests, while CLI modules without `test_cli_*.py` references have genuine gaps).
- **No dynamic penetration test / fuzzing:** SSRF, auth, and webhook findings are based on source inspection and AST analysis.

---

## 3. Detailed Findings by Audit Area

### 3.1 Security (Authn/z, Tenant Isolation, Secrets, Injection, CVEs)

#### Finding SEC-01 — Critical: 235 Open Dependabot Alerts (17 Critical, 104 High), 82.6% from Abandoned `legacy/filmfusion-v0/`
- **Severity:** Critical
- **Evidence:** Live GitHub API query `gh api 'repos/connorodea/video-studio/dependabot/alerts?state=open&per_page=100' --paginate` on 2026-12-12:
  - **Total open alerts:** `235` (`critical: 17`, `high: 104`, `medium: 81`, `low: 33`; `npm: 127`, `pip: 108`).
  - **By manifest:**
    - `legacy/filmfusion-v0/pnpm-lock.yaml`: **82** alerts (including 5 critical: Next.js RCE `GHSA-2464-fhr4-w9xw`, `GHSA-2xp9-vwfh-vxw4`, `CVE-2026-75604`, `GHSA-9qr9-h5gf-34mp`; `node-tar` DoS `CVE-2026-59873`).
    - `legacy/filmfusion-v0/package.json`: **40** alerts (including 4 critical Next.js RCEs).
    - `legacy/filmfusion-v0/backend/requirements.txt`: **72** alerts (including 7 critical: Pillow heap overflows/RCE `CVE-2026-112398`, `CVE-2026-112393`, `CVE-2026-112900`, `CVE-2026-112403`, `CVE-2023-50447`; `python-jose` algorithm confusion `CVE-2026-85394`, `CVE-2024-33663`).
    - `uv.lock` (active backend): **36** alerts across just **4 packages**:
      - `filelock` (`< 4.3.0`, patched `4.3.0`): 30 alerts (5 medium, 25 low — symlink/lock-recovery races).
      - `pyasn1` (`<= 0.6.4`, patched `0.6.5`): 4 high alerts (`CVE-2026-119194..119197` — quadratic CPU DoS).
      - `oauthlib` (`< 4.0.1`, patched `4.0.1`): 1 high alert (`CVE-2026-49272` — bearer token retrieval in device flow).
      - `opentelemetry-api` (`<= 1.45.1`, patched `1.45.2`): 1 medium alert (`CVE-2026-126360` — quadratic `traceparent` parsing DoS).
    - `web/pnpm-lock.yaml` (active frontend): **5** alerts across just **2 packages**:
      - `cross-spawn` (`< 7.1.1`, patched `7.1.1`): **1 critical** (`CVE-2026-137199`) + **2 high** (`CVE-2026-137197`, `CVE-2026-137198`).
      - `minimatch` (`<= 11.0.7`, patched `11.0.8`): 2 medium (`CVE-2026-140006`, `CVE-2026-118764`).
- **Action:** Split into two fast, high-impact tasks: `remove-legacy-filmfusion-v0-cves` (eliminates 194 alerts / 16 criticals immediately) and `remediate-active-dependency-cves` (patches all remaining 41 alerts across 6 packages).

#### Finding SEC-02 — High: Fail-Open Fish Agent Webhook Signature Verification & Process-Local Replay Dedupe
- **Severity:** High
- **Evidence:**
  - `src/video_studio/fish_agent_api.py:409-421`: In `_parse_fish_webhook(request)`, signature verification only runs `if secret:`. When `VS_FISH_WEBHOOK_SECRET` is empty (default), both `POST /v1/fish-agent/webhooks/inbound` (`:424`) and `POST /v1/fish-agent/webhooks/events` (`:447`) parse and accept arbitrary unauthenticated JSON payloads and write audit records.
  - `src/video_studio/config.py:428-443`: `production_problems()` checks `VS_SIGNING_SECRET`, `VS_PUBLIC_BASE_URL`, `VS_METRICS_TOKEN`, and `VS_STRIPE_WEBHOOK_SECRET`, but never checks `VS_FISH_WEBHOOK_SECRET` even when Fish agent is configured.
  - `src/video_studio/fish_agent.py:201-212`: `mark_event_seen()` keeps an in-memory `OrderedDict` (`_seen_event_ids`), so duplicates are not deduplicated across workers or restarts.
- **Action:** `harden-fish-agent-webhook-auth`.

#### Finding SEC-03 — High: No Automated Route-Auth Coverage Gate & Undocumented Proxy/CORS Trust Boundaries
- **Severity:** High
- **Evidence:**
  - Our AST pass across all 209 FastAPI routes on `main` identified 17 routes without `TenantId`/auth dependencies (`/health`, `/llms.txt`, `/ready`, `/metrics`, `/v1/billing/webhook`, `/v1/media/{token}`, `/v1/caption-styles/{style_id}/preview.png`, `/v1/studio/shared/{slug}*`, signed upload `PUT` routes, and 5 `/v1/fish-agent/*` routes). As `review-signup.md:76` also noted, **no automated test fails if a new PR adds a `/v1/*` route that accidentally omits `TenantId`**.
  - `deploy/server/compose.prod.yaml:85-86`: Uvicorn runs with `--proxy-headers --forwarded-allow-ips *`. While port 8080 binds to `127.0.0.1`, any container on the `default` or `monitoring` Docker network (or misconfigured reverse proxy) can spoof `X-Forwarded-For` / `X-Forwarded-Proto`. Restrict `--forwarded-allow-ips` to loopback/proxy CIDR.
  - `src/video_studio/` has zero CORS middleware (`review-signup.md:130`) and no `TrustedHostMiddleware` — the same-origin Next.js proxy assumption is undocumented and untested.
- **Action:** `enforce-route-auth-coverage-test`. (Note: `feat/signup-paywall` P1/P2 findings from `review-signup.md` were already remediated in commits `30039db` and `7cd87af`, though route-auth regression coverage remains absent on `main`.)

#### Finding SEC-04 — Medium: 11 Thread-Unsafe `preexec_fn=cpu_limits(...)` Subprocess Sites & Linux-Only Resource Caps
- **Severity:** Medium
- **Evidence:**
  - Direct grep found 11 `preexec_fn=cpu_limits(...)` sites on `main`: `src/video_studio/caption_pipeline.py:145`, `graphics/motion_worker.py:163`, `graphics/video_stage.py:118`, `ingest.py:185`, `media_library.py:567`, `production/moneyprinter.py:59`, `providers/voicebox.py:320`, `render.py:70,99`, `studio/jobs.py:582,647`, `voiceover.py:71`, plus `dubbing.py:216` on `origin/feat/localize-dub`.
  - Python's `subprocess` module documents that `preexec_fn` is unsafe in multi-threaded processes (FastAPI threadpool, Celery worker daemon threads for reaper/webhooks/schedules in `worker.py:142,153,170`) and can deadlock child forks on allocator/logging locks.
  - `render.py:35` also notes `cpu_limits` is a no-op on macOS, and `capture_output=True` buffers unbounded child stdout/stderr in memory (`feat/sculta-3d` fixed this in `b884bdb`, but FFmpeg/media workers on `main` still use unbounded `capture_output=True`).
- **Action:** `replace-thread-unsafe-preexec-fn`.

#### Finding SEC-05 — Good Controls Verified (Positive Findings)
- **Zero `shell=True`, `os.system`, `eval`, `exec`, `pickle.load`, or unsafe `yaml.load`** found anywhere in `src/video_studio/`.
- **SSRF protection (`netguard.py`):** Verified used on `studio/jobs.py` URL imports (with pinned `sni_hostname` + `trust_env=False`), `webhooks.py` (`follow_redirects=False`, `trust_env=False`), `director/media.py`, `descript_comp_import.py`, and `descript_handoff.py`.
- **MCP path-injection hardening:** Landed on `main` in `#374` (`mcp_server.py:184-198` `_existing_file`, `_safe_save_path`); `feat/sculta-3d` fixed its bypass in `a895dfe`.
- **Sentry secret scrubbing (`src/video_studio/telemetry.py:12-61`):** Drops 4xx, strips auth/cookie/Stripe headers and bodies, redacts `vs_*`, `sk_live_*`, `sk_test_*`, `Bearer`, signed media tokens, and hashes `tenant_id`.
- **Production container hardening (`deploy/server/compose.prod.yaml:20-24,127-134`):** `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, `pids_limit`, `mem_limit`, and network isolation (`monitoring` network only attached to `api`, not `postgres`/`redis`).

---

### 3.2 Reliability (Retries, Idempotency, Crash Recovery, Queue Backpressure, Migrations)

#### Finding REL-01 — High: 4-Way Alembic Migration Head Collision Across Pushed Branches
- **Severity:** High
- **Evidence:** Direct `git diff` + `git show` across pushed branches:
  - `origin/feat/signup-paywall`: `migrations/versions/signup_paywall_01.py` -> `down_revision = "studio_named_compositions_01"`
  - `origin/feat/p0-budget-recovery`: `migrations/versions/budget_recovery_01.py` -> `down_revision = "studio_named_compositions_01"`
  - `origin/feat/film-director`: `migrations/versions/film_director_manifest_01.py` -> `down_revision = "studio_named_compositions_01"`
  - `origin/feat/backend-job-events`: `migrations/versions/job_events_webhooks_01.py` -> `down_revision = "studio_named_compositions_01"`
  - Merging any two without re-chaining breaks `alembic upgrade head` (`Multiple head revisions are present`) and fails `scripts/gate.sh:59-60`.
- **Action:** `rechain-branch-alembic-migrations`.

#### Finding REL-02 — High: Single Shared Celery Queue + Infinite `JobDeferred` Retries + No Poison-Pill DLQ
- **Severity:** High
- **Evidence:**
  - `src/video_studio/worker.py:180-232`: `video_studio.generate` (multi-minute FFmpeg/Chromium renders with `_RENDER_SOFT_LIMIT` up to tens of minutes), `video_studio.agent_occurrence`, `video_studio.agent_outcome`, and `video_studio.publish_due` all dispatch to Celery's single default queue. Under a batch campaign, heavy renders monopolize all worker slots (`--concurrency=2` in `compose.prod.yaml:101`) and starve time-sensitive `publish_due` and agent schedule tasks.
  - `src/video_studio/worker.py:192-193`: `except JobDeferred as exc: raise self.retry(exc=exc, countdown=20, max_retries=None) from exc` — infinite retries every 20s with no TTL or max-deferral cap, hammering Redis/Postgres forever if a tenant's running job is wedged.
  - `src/video_studio/jobs.py:70-72,115-117`: Worker-lost jobs fail after `max_attempts()`, but there is no structured dead-letter queue/table or operator quarantine view for inspecting and selectively replaying poison-pill jobs.
- **Action:** `separate-celery-queues-and-dlq`.

#### Finding REL-03 — High: `Idempotency-Key` Missing on Bulk & Derivative Write Endpoints
- **Severity:** High
- **Evidence:**
  - `src/video_studio/api.py:573` accepts `Idempotency-Key` on `POST /v1/jobs` (and `studio_api.py`, `creative_render_api.py`, `creative_batch_api.py`, `commissioning_api.py` accept it on their routes).
  - However, `POST /v1/batches` (`api.py:1330-1331`), `POST /v1/jobs/{job_id}/edits` (`api.py:1454-1455`), `POST /v1/jobs/{job_id}/exports` (`api.py:1649-1650`), and `POST /v1/experiments` (`api.py:1920-1921`) do **not** accept `Idempotency-Key`. An AI agent retrying after a network timeout or `503` will duplicate entire multi-video batches or A/B experiments and burn monthly quota/provider spend.
- **Action:** `unify-idempotency-keys-on-write-routes`.

#### Finding REL-04 — High: Residual Budget Settlement & Provider Idempotency Gaps on `feat/p0-budget-recovery`
- **Severity:** High
- **Evidence:**
  - Commit `b167df6` fixed the 4 P1 findings from `review-p0.md` (OpenRouter director/research reservations, `reconcile_job_entries` wiring in `jobs.py`, VS-16-007 renumber).
  - Residual gaps verified at `b167df6:src/video_studio/providers/budget.py:135-149,666-723`:
    1. `settle()` does not check or emit an over-cap alert when actual settled cost exceeds the initial estimate and pushes a tenant over its cap (`review-p0.md` P2-A).
    2. `_lock_scope()` is a no-op when `_is_postgres(db)` is False — a SQLite deployment with tenant caps has zero concurrency serialization (`review-p0.md` P2-B).
    3. Replicate `Idempotency-Key` server-side honouring remains unverified (`providers/replicate.py:210-211`); a timeout before `prediction_id` persistence still risks double billing unless reconciled by metadata lookup.
- **Action:** `harden-budget-settlement-and-provider-idempotency`.

---

### 3.3 Tests & Quality (Flaky Tests, Coverage Gaps)

#### Finding TST-01 — High: `tests/test_cli_desktop.py` Load-Sensitive Timeouts & Uncached FFmpeg Fixtures
- **Severity:** High
- **Evidence:**
  - `tests/test_cli_desktop.py:320-353` (`test_timeout_and_signal_reap_stream_processes`): spawns a fresh Python subprocess (`subprocess.Popen([sys.executable, "-c", "from video_studio.cli import main; ..."])`) with `--timeout 4` (`stop="timeout"`). Under concurrent gate/agent load (host load 45–85 observed in `STATE.md`), importing `video_studio.cli` + running local `ffprobe` takes >4 s, so `--timeout 4` kills the process **before** the fake `ssh` script ever executes or writes `(peer / "processes")`, failing `assert (peer / "processes").is_file()` or hitting `runner.wait(timeout=20)`.
  - Additionally, `fixture()` (`tests/test_cli_desktop.py:56-62`) runs real `ffmpeg -c:v libx264` fresh for every single test function instead of reusing a module-scoped fixture file, compounding CPU contention under load.
- **Action:** `fix-flaky-cli-desktop-timeouts`.

#### Finding TST-02 — Medium: 39 Source Modules Unreferenced in `tests/` (Including Key CLI & API Surfaces)
- **Severity:** Medium
- **Evidence:** Static module cross-reference scan across `292` Python modules in `src/video_studio/` vs `321` files in `tests/` found **39 modules unreferenced by module name in any test file**, led by:
  - CLI modules: `cli_creative.py` (312 LOC), `cli_commissioning.py` (225 LOC), `cli_record.py` (199 LOC), `cli_drafts.py` (158 LOC), `cli_account.py` (89 LOC), `cli_styles.py` (88 LOC), `cli_production.py` (88 LOC), `cli_webhooks.py` (86 LOC), `cli_uploads.py` (77 LOC), `cli_fonts.py` (37 LOC). *(Note: `feat/cli-wave1-integration` adds `test_cli_creative.py`, `test_cli_descript.py`, `test_cli_studio.py`, `test_cli_json_sweep.py`, `test_cli_misc_api.py`, which will close part of the CLI gap once merged, but `main` itself lacks them today.)*
  - Backend/Descript/API modules: `descript_agent_jobs.py` (345 LOC), `descript_drive_import.py` (296 LOC), `descript_search.py` (293 LOC), `creative_element_api.py` (256 LOC), `studio/drive_put.py` (246 LOC), `descript_import.py` (221 LOC), `descript_projects.py` (214 LOC), `caption_api.py` (189 LOC), `commissioning_api.py` (188 LOC), `graphql_api.py` (21 LOC).
- **Action:** `backfill-untested-api-and-cli-modules`.

#### Finding TST-03 — Medium: Skipped-by-Default 3D Determinism Test & Missing Parameterized Cross-Tenant Matrix
- **Severity:** Medium
- **Evidence:**
  - On `origin/feat/sculta-3d`, the MP4 turntable test (`tests/test_sculta.py:307-350`) skips whenever the external `sculta` binary is absent (`review-p0.md:76,83`), and does not run a default-suite two-render SHA-256 determinism check against a committed GLB fixture.
  - Cross-tenant 404 isolation tests are scattered ad-hoc across individual feature test files; there is no unified parameterized tenant-isolation matrix covering every newly added resource family (Studio projects/assets/compositions, Creative designs/batches, Commissioning, Budget ledger, Renders).
- **Action:** `add-default-run-3d-determinism-and-tenant-matrix`.

---

### 3.4 Performance (80-Minute Gate, Render Throughput)

#### Finding PERF-01 — High: Monolithic ~80-Minute Local Gate (`scripts/gate.sh`) Without Parallel Sharding or `.env` Isolation
- **Severity:** High
- **Evidence:**
  - `scripts/gate.sh:62` runs `uv run pytest -q` sequentially across all 321 test files / 6,200+ test cases in a single process (~80 minutes wall time observed in `STATE.md`, where only 1–2 gates can run concurrently on a 10-core MacBook).
  - Ironically, `scripts/gate_shards.py` (`split_shards` + `read_junit`, 68 lines) **already exists** on `main`, but is wired only to `scripts/modal_gate.py` (banned by `VS_GATE_REMOTE=0`), never to local parallel execution!
  - `scripts/gate.sh:11` hardcodes `DOCKER_CONTEXT=orbstack` and `:51-52` unconditionally calls `docker compose up -d --wait redis` even when host Redis `:6379` is already listening, breaking whenever OrbStack/Docker Desktop is down (requiring an ad-hoc external shim `$L/bin/docker`).
  - `scripts/gate.sh` does **not** isolate `.env` — live keys in `.env` caused 13 test failures in Gate #4 (`STATE.md:49,53`), requiring an external wrapper `gate-noenv.sh`.
  - `scripts/gate.sh:29-34` still auto-escalates to Modal when 1-min load > `2 * ncpu`, violating the owner rule (`VS_GATE_REMOTE=0`) whenever a developer forgets to export it.
- **Concrete Sharding Architecture:**
  1. Isolate `.env` inside `gate.sh` (pass `VS_ENV_FILE=/dev/null` or run in an isolated env / temp rename trap) and default `VS_GATE_REMOTE=0`.
  2. Reuse host Redis `:6379` via `nc -z 127.0.0.1 6379` exactly like Postgres `:55432`.
  3. Run `scripts/gate_shards.py` locally with `N` workers (`--shards "${VS_GATE_SHARDS:-4}"`), giving each shard its own Postgres database (`video_studio_test_s{i}`) and JUnit XML report, aggregating results via `read_junit` (checking `db_skips == 0`). Expected wall-time reduction: **~80 min -> ~12–18 min** on Apple Silicon (4–5× speedup).
  4. Add `--fast` (non-ffmpeg/non-chromium/non-whisper unit+API tier, <90 s) for rapid dev iteration while keeping full sharded run as the `--post-status` merge bar.
- **Action:** `shard-and-parallelize-local-gate`.

#### Finding PERF-02 — High: Single-Chromium Sequential Frame Capture Bottleneck in Graphics/Composition Rendering
- **Severity:** High
- **Evidence:**
  - `src/video_studio/graphics/capture.mjs` steps sequentially through frames `0..frames-1` in a single Chromium process (`page.screenshot()` -> stdout pipe to FFmpeg). For a 60-second 1080p @ 30fps (1,800 frames) or 60fps (3,600 frames) animated composition, rendering is strictly single-threaded per scene.
  - `src/video_studio/graphics/creative_spec.py:351` already anticipates `frame_ranges`, and `PARITY.md` Rank 2 (R7) details deterministic chunk partitioning (`chunk_frames=90`) -> parallel sandboxed Chromium workers -> lossless `ffmpeg -f concat -safe 0 -i chunks.txt -c copy` -> single-pass audio mux -> `verify_video_cadence`/`verify_audio_clock`.
- **Action:** `parallel-chunk-chromium-render`.

---

### 3.5 Architecture Duplication & Merge Hygiene

#### Finding ARCH-01 — High: Two Competing Animation Packages (`src/video_studio/anim/` vs `src/video_studio/animation/`) + Subprocess Adapter
- **Severity:** High
- **Evidence:**
  - `origin/main` has `src/video_studio/anim/` (`contracts.py`, `plan.py`, `rig.py`, `sheet.py`, `shot.py`, `rig_scene.js`, `shot_scene.js`, extended by `feat/vs14-005-voice-timing` with `voice.py`, `timing.py`, `bind.py`, `validate.py`) rendering deterministically through `graphics/render.py`.
  - `origin/main` ALSO carries `src/video_studio/studio/animation.py` (19.9 KB), a subprocess adapter to private external repo `connorodea/AnimationUnlimited` (hardcoded 16:9 @ 24fps, always calls paid LLM/image APIs, broken `setuptools` packaging noted in its own docstring at lines 22–23).
  - `origin/feat/unify-animationunlimited` (`2e72268`, 78 commits, 142 files, +17,213 LOC) introduces a complete second package `src/video_studio/animation/` (its own planner, director, providers, OpenRouter client, captions, Resolve connector, and OpenToonz Docker renderer).
  - Directly violates the owner execution mandate (`docs/agent/AIVIDIO_NATIVE_PRODUCTION_PROMPT.md` @ `7673d62`: finish native deterministic `anim/` before adding any renderer; never maintain two animation engines).
- **Action:** `retire-duplicate-animation-stack`.

#### Finding ARCH-02 — High: Unreworked Architecture Duplicates Across Held `tools-*` and `motion-*` Branches
- **Severity:** High
- **Evidence:** Cross-checking `converge-review.md` against current branch tips on 2026-12-12:
  - **Already reworked (verified via `git show`):**
    - `feat/film-director` (`86cc732`): deleted `film_renderer.py` (919 LOC) and `shot_gate.py` (254 LOC); reworked onto `ChannelProfileVersion`, DB manifest (`film_director_manifest_01.py`), `commissioning`, and `graphics.render`.
    - `feat/tools-ffmpeg` (`e2149bc`): reworked onto `storage.sign`, `studio/jobs.py`, and `render._ffmpeg`.
  - **Still unreworked (identical tips to `converge-review.md`):**
    - `feat/tools-generative` (`893bb5b`): duplicate `DEFAULT_*` pricing table + `VS_TOOLS_PRICING_JSON` instead of `providers/budget.py` reservations.
    - `feat/tools-audio` (`bf212f7`): re-implements `align.WhisperAligner` in `transcribe`; duplicates `audio_polish` denoise/loudness and `film_sfx.py`.
    - `feat/tools-enhance` (`8d25696`): duplicates `audio_polish` denoise/loudness (`VS-08-010`).
    - `feat/motion-librosa` (`f546db1`): duplicates `render._ffmpeg`/`probe`/caption code in `motion/engines/beats.py` and introduces a second `MotionEngine` registry (`motion/base.py`).
    - `feat/motion-lemo-styles` (`019b674`) & `feat/motion-pixelfx` (`8ff282c`): wrap `graphics/render.py` inside the redundant `MotionEngine` layer (and `pixelfx` overlaps `feat/creative-pixel-magnifier` + vendors ~40 JS files).
    - `feat/motion-manim` (`414c870`): adds a Manim subprocess renderer violating the native-animation gate (park/drop until `VS-15-005` after `VS-14-006`).
- **Action:** `converge-held-tools-and-motion-branches`.

#### Finding ARCH-03 — Medium: Monolithic God Files Causing Multi-Branch Merge Conflicts Every Wave
- **Severity:** Medium
- **Evidence:** `wc -l` on `origin/main` + `converge-review.md:30`:
  - `src/video_studio/api.py`: **2,232 LOC** (5 branches conflict)
  - `src/video_studio/cli.py`: **2,117 LOC** (9 branches conflict)
  - `src/video_studio/mcp_server.py`: **1,776 LOC** (4 branches conflict)
  - `src/video_studio/media_library.py`: **1,709 LOC**
  - `src/video_studio/agent/tools.py`: **1,539 LOC**
  - `src/video_studio/studio_api.py`: **1,268 LOC**
  - `src/video_studio/client.py`: **819 LOC** (6 branches conflict)
  - `uv.lock` (3+ branches conflict as binary diff).
- **Action:** `split-monolithic-api-cli-mcp-god-files`.

#### Finding ARCH-04 — Medium: 17 MB Binary Font Committed Directly Into Git (`feat/localize-dub`)
- **Severity:** Medium
- **Evidence:** `git diff --stat origin/main...origin/feat/localize-dub` shows `src/video_studio/assets/fonts/NotoSansCJKsc-Bold.otf | Bin 0 -> 17002248 bytes` (17.0 MB) committed directly into git alongside Arabic/Hebrew fonts. Committing multi-megabyte binary fonts bloats every clone, worktree, and packfile permanently (unlike `scripts/effects_pack.py`, which keeps the 150 MB effects pack out of git with SHA-256 verification).
- **Action:** `decouple-binary-font-assets-from-git`.

#### Finding ARCH-05 — Medium: `plan.json` Task ID Collisions & Backlog Drift (15 `In Review` Tasks)
- **Severity:** Medium
- **Evidence:**
  - `review-p0.md:50,84` identified two live task ID collisions across branches: `VS-16-001` (claimed by both `p0-budget-recovery` and `showrunner-research-tools`) and `VS-15-008` (claimed by both `sculta-3d` and `docs/content-engine-spec`).
  - `converge-review.md:72-83` confirmed 14 pushed branches never cited or updated `plan.json` / Todoist IDs.
  - `OPEN_TASKS.md` shows **15 tasks stuck in `In Review`** (including P0 `VS-12-001` and native-animation gates `VS-14-002`/`VS-14-003`), blocking downstream P1 work (`VS-14-006`, `VS-14-007`).
- **Action:** `reconcile-plan-json-ids-and-in-review-backlog`.

---

### 3.6 API & Agent DX vs. Competitors (Remotion, Shotstack, Descript)

Based on `PARITY.md` and direct inspection of `origin/main` + Wave 1–3 branches (`cli-wave1-integration`, `cli-whop-style`, `backend-job-events`, `cli-job-events`, `backend-timeline-render`, `cli-renders`, `mcp-parity`, `backend-error-envelope`):

- **Already Strong / Merging Now:**
  - Descript-class text-based editing (`studio/textedit.py`), filler/silence/retake removal, Underlord-like editing agent, 22+ animated caption styles, NLE exports (OTIO/FCPXML/EDL), 139 MCP tools (`#374`), uniform error envelope (`#375`), SSE job streaming (`feat/backend-job-events`), declarative `RenderSpec` v1 (`feat/backend-timeline-render` + `feat/cli-renders`), Whop-style CLI (`feat/cli-whop-style` with `--json`, `--format jsonl`, `--llms` manifest, clack rails).
- **Competitor Gaps Already Covered by `plan.json` (NO duplicate improvement tasks created):**
  - Face-tracking auto-reframe (D9 / `PARITY.md` Lane 7) -> **covered by `VS-07-004`**
  - Multilingual captions & dubbing (`feat/localize-dub`) -> **covered by `VS-07-006`**
  - Output formats GIF, VTT, green-screen captions (S11 / D6 partial) -> **covered by `VS-08-009`**
  - Audio polish: loudness normalization, neural denoise, waveform overlay (D3 / `PARITY.md` Lane 6) -> **covered by `VS-08-010`**
  - Self-serve Overdub voice cloning & voice design (D2 / `PARITY.md` Lane 6) -> **covered by `VS-10-006`**
  - Consistent characters & generative media (S9 partial) -> **covered by `VS-10-008`**
  - Motion-graphics template packs (R13) -> **covered by `VS-10-009`**
  - Music beat & lyric sync (R9 partial) -> **covered by `VS-10-010`**
  - Multi-speaker podcast / dialogue editing (D7 / `PARITY.md` Lane 7) -> **covered by `VS-10-011`**
  - Eye-contact gaze correction (D5) -> **covered by `VS-10-012`**
  - Interactive browser timeline/composition player (R5 / `PARITY.md` Lane 8) -> **covered by `VS-08-005`** (timeline editor)
- **Net-New High-Impact Competitor & DX Gaps (Improvement Tasks Created):**
  1. **Code-first TS/JSX Composition SDK (`@aividio/sdk`)** — MIT-licensed Remotion equivalent running on our existing sandboxed Chromium runtime (`R1–R4`, `R11–R14`) -> `build-code-first-composition-sdk`.
  2. **`RenderSpec` v2 FX + Parameterized Templates (`{{merge}}`) + Inline `ProviderRef` Materialization** — closes Shotstack Edit/Templates/Create (`S1–S6`, `S9`, removing the `RenderError` block at `render_spec_job.py:609,627,789`) -> `extend-render-spec-v2-templates-and-inline-providers`.
  3. **Ingest Transforms + Durable Serve Asset Registry + Per-Render External Destinations** — closes Shotstack Ingest/Serve/Destinations (`S7`, `S8`, `S12`) -> `add-ingest-serve-and-tenant-destinations`.
  4. **Competitor-Copy Cleanup & MVP Spend Safety** — `feat/cli-wave1-integration` / `feat/mvp-acceptance` exposes `cli_descript.py` ("Descript-compatible adapter routes", conflicting with owner no-copy rule per `converge-review.md:15`) and `scripts/mvp_acceptance.sh:20` defaults to `MVP_OFFLINE=0` (auto-spending OpenRouter/Fish/Deepgram/Pexels whenever keys exist) -> `neutralize-descript-adapter-branding-and-gate-mvp-spend`.

---

### 3.7 Documentation Hygiene & Contract Drift

#### Finding DOC-01 — Medium: `docs/API.md` Contradicts Merged `#375` Error Envelope; `llms.py` Outdated
- **Severity:** Medium
- **Evidence:**
  - `docs/API.md:95`: Still states `"Every non-2xx response is a JSON object with a single top-level detail field."` — directly contradicted by `#375` (`docs/ERRORS.md:3-34`), which returns both `detail` and structured `error: {code, message, status, retryable, request_id, details}` with `X-Request-ID`.
  - `src/video_studio/llms.py:1-43`: Does not document the `error` envelope, `video-studio` CLI (`--json` / `--llms`), SSE `/v1/jobs/{id}/events`, or `POST /v1/renders`.
- **Action:** `sync-api-error-envelope-and-llms-docs`.

#### Finding DOC-02 — Low: Stale Domain, Disk Path, Rhubarb, and Operator PII References Across Docs
- **Severity:** Low
- **Evidence:** Direct `grep` on `main`:
  - `CONTRIBUTING.md:17`: Still points worktrees to `/Volumes/ToshibaODEA/worktrees/FilmFusion/` instead of `/Volumes/GDriveODEA/worktrees/video-studio/`.
  - `docs/CLI.md:257`, `docs/FISH_WHATSAPP_AGENT.md:41,46-47`, `docs/CUSTOMER_JOURNEYS.md:605,627`, `scripts/release.sh:24`: Reference `studio.medicalrxlab.com` (partially fixed on `feat/domain-aividio`, not yet merged to `main`).
  - `docs/STATUS-2026-10-23.md:8,32,36,98`: Contains legacy host and operator email addresses (`nate@medicalrxlab.com`, `nathanieljgriffis@gmail.com`).
  - `docs/animation-studio/coding_agent_tasks.md:105`, `pipeline_architecture.md:38,61,149,200`, `agent_prompts.md:187`: Still instruct agents to run `Rhubarb` CLI despite `VS-14-005` rejecting un-audited Rhubarb in favor of word-time visemes (`review-p0.md:23`).
- **Action:** `clean-stale-domain-worktree-and-rhubarb-docs`.

---

### 3.8 Operations, Observability & Deploy (`studio.aividio.com` Cutover)

#### Finding OPS-01 — High: `studio.aividio.com` Cutover Readiness & Split Dry-Run vs. Live Runbook
- **Severity:** High
- **Evidence:**
  - On `main`, `scripts/release.sh:24` still defaults `SERVER_URL` to `https://studio.medicalrxlab.com`, and `deploy/server/README.md:7,31,52` still points to `studio.medicalrxlab.com` and `studio@medicalrxlab.com`.
  - `feat/domain-aividio` (`93c7950`) updates repo configs and adds a 301 block in `deploy/server/nginx-video-studio.conf`, but:
    1. `nginx-video-studio.conf:15,42` includes `snippets/vs-security.conf` — must verify presence on `HetznerVS` before reload (`converge-review.md:13`).
    2. `nginx-video-studio.conf` 301 block is `listen 80` only until manual certbot 443 provisioning (`review-signup.md:126`).
    3. `docs/DOMAIN_CUTOVER.md` combines Phase 0 dry-run with Phases 1–6 live destructive DNS/Nginx commands; splitting into an automated read-only preflight check + gated live runbook prevents accidental live execution.
    4. `.env.example` and `config.py` overlap with `feat/signup-paywall` and must be resolved in merge order 1 -> 2.
- **Action:** `complete-studio-aividio-cutover-readiness`.

#### Finding OPS-02 — Medium: Observability Gaps for Budget Burn, Deferred-Job Starvation, Worker Memory & Unused OTel
- **Severity:** Medium
- **Evidence:**
  - `deploy/prometheus/alerts.yml` (6 rules: `APIDown`, `High5xxRate`, `SlowRequests`, `QueueBacklog`, `JobsFailing`, `NoWorkers`) and `deploy/server/monitoring/rules.yml` (14 host/container rules) have **zero alerts** for:
    - Provider budget burn rate / `uncertain` un-reconciled ledger entries (paid spend leak detection)
    - Celery queue starvation / stuck `JobDeferred` loops
    - Worker container RSS approaching `mem_limit: 3500m` (`compose.prod.yaml:112`) before OOM kill
    - `worker_loop_last_run_timestamp_seconds` staleness (exported in `worker.py:70`, but not alerted on!)
  - `opentelemetry-api` sits in `uv.lock` (triggering Dependabot `#183` `CVE-2026-126360`) with **zero imports** in `src/video_studio/` — either prune the unused transitive surface or wire lightweight W3C `traceparent` correlation cleanly.
- **Action:** `add-budget-queue-and-worker-observability-alerts`.

---

### 3.9 Cost Controls

#### Finding COST-01 — High: Fragmented Cost Tracking Across 3 Subsystems & Missing Per-Tenant Subprocess Compute Quotas
- **Severity:** High
- **Evidence:**
  - Three separate cost/usage trackers exist with no unified hard cap:
    1. `providers/budget.py` (enhanced on `feat/p0-budget-recovery`) — tracks Replicate/fal/OpenRouter per-job/tenant/deployment USD caps.
    2. `agent/cost` (`agent_cost_api.py`, `VS-13-006`) — tracks conversational agent LLM spend separately.
    3. `studio_usage` (`db.py:884`, `docs/AGENT_API.md:264`: `"Nothing is billed from them yet"`) — records `media_minutes`, `renders`, `images`, `animated_minutes`, `tts_chars` without enforcing spend caps or linking to Stripe/plan entitlements.
  - `feat/tools-generative` (`893bb5b`) adds a **fourth** pricing source (`VS_TOOLS_PRICING_JSON` + `DEFAULT_*`) with estimates only and no persisted reservations (`converge-review.md:22`).
  - `feat/sculta-3d` `model3d_api.py:117-157` has no per-tenant concurrency limit or CPU quota on synchronous subprocess spawns (`review-p0.md:87`), allowing one tenant to tie up 300 s of CPU per request.
  - `feat/mvp-acceptance` `scripts/mvp_acceptance.sh:20` calls paid providers whenever `.env` keys exist unless `MVP_OFFLINE=1` is passed (`converge-review.md:15`).
- **Action:** `unify-cost-controls-and-per-tenant-compute-quotas` (plus `converge-held-tools-and-motion-branches` and `neutralize-descript-adapter-branding-and-gate-mvp-spend`).

---

### 3.10 Future Software: Reusable Components Worth Extracting

Four battle-tested subsystems built during Video Studio's development directly solve recurring problems across Connor's other repositories (Juricratic, Gitamesh, ClippingPro, future AI SaaS apps) and should be extracted once stabilized:

| Extraction Candidate | Source in `video-studio` | Target Reuse Value | Improvement Plan Task |
|---|---|---|---|
| **`local-gate`** (Sharded local CI + GitHub status poster) | `scripts/gate.sh`, `scripts/gate_shards.py`, `gate-noenv.sh` | Zero-GitHub-Actions repos need `.env`-isolated, host-DB-reusing, multi-shard pytest + lint + license + `local-gate` commit-status verification out of the box. | `extract-local-gate-runner-package` |
| **`agent-lane-kit`** (Multi-agent worktree & review harness) | `/Volumes/GDriveODEA/lanes/video-studio-cli-loop-24h/` (`or-lane`, `union_resolve.py`, `RESULT.md`/lock protocol, cold-review prompts) | Enforces model-cost guardrails (e.g., blocking Opus on OpenRouter), clean worktree lifecycle on `/Volumes/GDriveODEA`, Gitamesh lock hygiene, and cold-review handoffs across any multi-agent build loop. | `extract-agent-lane-orchestration-kit` |
| **`agent-cli-kit`** (Whop-style agent-first Python CLI kit) | `feat/cli-whop-style` (`cli_style.py`, `cli_rails.py`, `cli_output.py`, `cli_catalog.py`) | Drop-in `--json` / `--format jsonl` / `--llms` manifest, clack rails, non-TTY safe `--yes` confirmation guards, exit-code taxonomy, and `httpx` transport error mapping for every future Python CLI. | `extract-agent-cli-style-kit` |
| **`provider-budget-ledger`** (Transactional AI spend ledger) | `feat/p0-budget-recovery` (`src/video_studio/providers/budget.py`, `migrations/versions/budget_recovery_01.py`) | PostgreSQL advisory-locked `reserve -> record_request -> settle / release / mark_uncertain` state machine with idempotency keys and crash reconciliation — reusable by any LLM/media app to prevent runaway API bills. | `extract-provider-budget-ledger-package` |

---

## 4. `plan.json` Deduplication Map

Every existing `plan.json` task (122 total) was checked before generating `.claude/improvement-plans/*.json`. Findings already tracked in `plan.json` were **not** duplicated:

| Audit / Competitive Gap | Existing `plan.json` Task | Current Status |
|---|---|---|
| Live Stripe subscriptions, annual pricing, top-ups | `VS-05-002`, `VS-10-002` | In Progress / Backlog |
| YouTube uploader repair & multi-platform publishing | `VS-06-003`, `VS-07-010`, `VS-09-001`, `VS-12-001`, `VS-12-003` | In Review / In Progress / Backlog |
| Long video to shorts (Magic Clips parity) | `VS-07-003` | Backlog |
| Face-tracking auto-reframe (`PARITY.md` Lane 7) | `VS-07-004` | Backlog |
| Multilingual captions & dubbing (`feat/localize-dub`) | `VS-07-006` | In Review |
| Browser timeline editor / interactive preview (`PARITY.md` R5) | `VS-08-005` | Backlog |
| GIF / VTT / green-screen / 60fps output (`PARITY.md` S11, D6) | `VS-08-009` | Backlog |
| Audio polish: loudness, neural denoise, waveform (`PARITY.md` D3) | `VS-08-010` | Backlog |
| Visual style presets & model tier (`feat/film-director`) | `VS-08-012` | Backlog |
| Higher resolution 2K/4K & 10–30 min exports | `VS-08-013` | Backlog |
| Free public safe-zone / SRT / hook tools | `VS-09-005` | Backlog |
| Team workspaces, invites, roles | `VS-10-001` | Backlog |
| Self-serve voice cloning / Overdub (`PARITY.md` D2) | `VS-10-006` | Backlog |
| AI music generation (`tools-audio`) | `VS-10-007` | Backlog |
| Consistent characters / generative effects (`tools-generative`) | `VS-10-008` | Backlog |
| Motion-graphics scenes (`motion-lemo-styles`, `motion-pixelfx`) | `VS-10-009` | Backlog |
| Music beat & lyric sync (`motion-librosa`) | `VS-10-010` | Backlog |
| Multi-speaker podcast / dialogue videos (`PARITY.md` D7) | `VS-10-011` | Backlog |
| Face swap & eye-contact correction (`PARITY.md` D5) | `VS-10-012` | Backlog |
| Native character explainer animation (`anim/`) | `VS-14-002`..`VS-14-007` | In Review / Backlog |
| Math explainer & numeric verifier (`motion-manim` successor) | `VS-15-005`, `VS-15-006` | Backlog |

---

## 5. Complete Improvement Task Index (32 Proposed Plans)

All 32 tasks are written to `.claude/improvement-plans/<id>.json` and indexed in `.claude/improvement-plans/index.json`:

| # | ID | Category | Impact | Effort | Audit Finding |
|---:|---|---|---|---|---|
| 1 | `remove-legacy-filmfusion-v0-cves` | `security` | high | small | SEC-01 |
| 2 | `remediate-active-dependency-cves` | `security` | high | small | SEC-01 |
| 3 | `harden-fish-agent-webhook-auth` | `security` | high | small | SEC-02 |
| 4 | `enforce-route-auth-coverage-test` | `security` | high | small | SEC-03 |
| 5 | `rechain-branch-alembic-migrations` | `devops` | high | small | REL-01 |
| 6 | `fix-flaky-cli-desktop-timeouts` | `missing-tests` | high | small | TST-01 |
| 7 | `shard-and-parallelize-local-gate` | `performance` | high | medium | PERF-01 |
| 8 | `unify-idempotency-keys-on-write-routes` | `bug` | high | medium | REL-03 |
| 9 | `separate-celery-queues-and-dlq` | `architecture` | high | medium | REL-02 |
| 10 | `harden-budget-settlement-and-provider-idempotency` | `bug` | high | medium | REL-04 |
| 11 | `complete-studio-aividio-cutover-readiness` | `devops` | high | medium | OPS-01 |
| 12 | `unify-cost-controls-and-per-tenant-compute-quotas` | `product-gap` | high | medium | COST-01 |
| 13 | `retire-duplicate-animation-stack` | `architecture` | high | medium | ARCH-01 |
| 14 | `add-ingest-serve-and-tenant-destinations` | `product-gap` | high | medium | PARITY-S7/S8/S12 |
| 15 | `parallel-chunk-chromium-render` | `performance` | high | large | PERF-02 / PARITY-R7 |
| 16 | `converge-held-tools-and-motion-branches` | `architecture` | high | large | ARCH-02 |
| 17 | `build-code-first-composition-sdk` | `product-gap` | high | large | PARITY-R1..R4 |
| 18 | `extend-render-spec-v2-templates-and-inline-providers` | `product-gap` | high | large | PARITY-S1..S6/S9 |
| 19 | `neutralize-descript-adapter-branding-and-gate-mvp-spend` | `ux` | medium | small | PARITY-DX / COST-01 |
| 20 | `sync-api-error-envelope-and-llms-docs` | `docs` | medium | small | DOC-01 |
| 21 | `decouple-binary-font-assets-from-git` | `tech-debt` | medium | small | ARCH-04 |
| 22 | `reconcile-plan-json-ids-and-in-review-backlog` | `tech-debt` | medium | small | ARCH-05 |
| 23 | `add-default-run-3d-determinism-and-tenant-matrix` | `missing-tests` | medium | small | TST-03 |
| 24 | `extract-agent-cli-style-kit` | `architecture` | medium | small | FUTURE-03 |
| 25 | `replace-thread-unsafe-preexec-fn` | `security` | medium | medium | SEC-04 |
| 26 | `backfill-untested-api-and-cli-modules` | `missing-tests` | medium | medium | TST-02 |
| 27 | `add-budget-queue-and-worker-observability-alerts` | `devops` | medium | medium | OPS-02 |
| 28 | `extract-local-gate-runner-package` | `architecture` | medium | medium | FUTURE-01 |
| 29 | `extract-agent-lane-orchestration-kit` | `architecture` | medium | medium | FUTURE-02 |
| 30 | `extract-provider-budget-ledger-package` | `architecture` | medium | medium | FUTURE-04 |
| 31 | `split-monolithic-api-cli-mcp-god-files` | `tech-debt` | medium | large | ARCH-03 |
| 32 | `clean-stale-domain-worktree-and-rhubarb-docs` | `docs` | low | small | DOC-02 |
