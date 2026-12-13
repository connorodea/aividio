# Operations Runbook

## Production mode (VS_ENV)

`VS_ENV` is `development` (default), `staging` or `production`. With `VS_ENV=production` the API refuses to start,
naming every bad setting in one error:

- `VS_SIGNING_SECRET` must be at least 32 characters.
- `VS_PUBLIC_BASE_URL` must be https and must not be localhost or a loopback address.
- `VS_METRICS_TOKEN` must be set.
- `VS_STRIPE_WEBHOOK_SECRET` must be set when `VS_STRIPE_SECRET_KEY` is set.
- `VS_RESEND_API_KEY` and `VS_AUTH_EMAIL_FROM` must be set so verification and password-reset emails are delivered instead of suppressed.

The error quotes no values. `GET /ready` runs the same checks on the running settings: it answers 503 with
`"config": "bad"` and `"config_problems"` naming the settings. `VS_SENTRY_ENVIRONMENT` follows `VS_ENV` unless it is
set explicitly.

## Prometheus

Add this service to `compose.yaml` to run Prometheus alongside the stack:

```yaml
  prometheus:
    image: prom/prometheus:v3.1.0
    command:
      - --config.file=/etc/prometheus/prometheus.yml
      - --storage.tsdb.retention.time=30d
    volumes:
      - ./deploy/prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro
      - ./deploy/prometheus/alerts.yml:/etc/prometheus/alerts.yml:ro
      - ./metrics_token:/etc/prometheus/metrics_token:ro
      - prom_data:/prometheus
    ports:
      - "127.0.0.1:9090:9090"
    depends_on:
      - api

volumes:
  prom_data:
```

`/metrics` answers 503 until `VS_METRICS_TOKEN` is set on the API, so set it and write the same value to the token
file (`metrics_token`, one line). `deploy/prometheus/prometheus.yml` reads that file. UI: http://127.0.0.1:9090 (alerts at
`/alerts`). Prometheus must be on the same compose network as `api` since it scrapes `api:8080`.

## Alerts

**APIDown** (page): scrape of `api:8080/metrics` fails for 2 minutes — the API process is down or
the route is broken. Check (1) `docker compose ps api`, (2) `docker compose logs api --tail 200`,
(3) `curl http://127.0.0.1:8080/health`.

**High5xxRate** (page): >5% of requests to a route return 5xx over 10m (min 20 requests).
Check (1) API logs for tracebacks, (2) postgres health/connectivity, (3) recent deploys or
migrations that could break handlers.

**SlowRequests** (ticket): p95 of non-media routes exceeds 2s for 10m — media streaming routes
are excluded since large payloads dominate their latency. Check (1) DB query performance
(`pg_stat_statements`, slow query log), (2) API logs for slow requests, (3) host CPU/memory/IO
pressure.

**QueueBacklog** (ticket): >50 jobs in `queued` status for 15m — workers can't keep up.
Check (1) `docker compose ps worker`, (2) worker logs for errors/restarts, (3) raise
`--concurrency` or scale worker replicas.

**JobsFailing** (page): the cumulative `failed` counter jumps by more than 5 in 30m — jobs are
erroring at a rate worth waking someone. Check (1) which job types are failing (DB job table /
worker logs), (2) worker logs for tracebacks, (3) disk space on the `video_data` volume.

**NoWorkers** (ticket): jobs queued but none running for 10m — the celery worker is likely dead.
Check (1) `docker compose ps worker`, (2) `docker compose restart worker`, (3) worker logs for
startup failures (OOM, bad config).

**WorkerSupervisorStale** (page): a worker background supervisor loop (`reaper`, `webhook`, or
`agent-schedules`) has not finished a pass in over 5 minutes (`time() - worker_loop_last_run_timestamp_seconds > 300`
for 2m). Stale jobs will stop being reaped and webhooks/schedules will stall. Check (1)
`docker compose ps worker worker-fast`, (2) `docker compose logs worker worker-fast --tail 300`,
(3) Postgres/Redis connectivity and restart the stalled worker container.

**DeferredJobStarvation** (ticket): more than 15 `JobDeferred` retries (`vs_jobs_deferred_total`)
occurred over 15m for 10m — tenants are hitting concurrency caps repeatedly and queued jobs risk
failing at `VS_JOB_DEFER_MAX_SECONDS`. Check (1) running vs queued jobs per tenant in Postgres,
(2) worker logs for stuck or unusually slow FFmpeg renders, (3) `VS_JOB_DEFER_MAX_SECONDS` and
worker `--concurrency`.

**CeleryQueueStarvation** (ticket): per-queue Redis depth (`vs_queue_depth{queue="..."}`) exceeds
20 on `fast`/`publish` or 50 on `render` for 10m — consumers for that queue are stalled or
undersized. Check (1) `docker compose ps worker worker-fast`, (2) Redis `LLEN render`, `LLEN fast`,
`LLEN publish`, (3) worker logs for OOM kills, deadlocks, or crash loops, and scale worker replicas
if healthy.

**BudgetUncertainBacklog** (ticket): `vs_budget_uncertain_entries > 0` for 15m — one or more paid
provider ledger entries remain in `state="uncertain"` and keep their reserved USD locked fail-closed
against caps. Check (1) `video-studio budget list --state uncertain --json`, (2) verify whether the
external provider billed the call using `provider_request_id` in the provider dashboard, (3) resolve
with `video-studio budget reconcile <id> --actual-usd <usd> --note "..."` or `--release`.

**BudgetBurnSpike** (page): deployment-wide settled provider spend (`vs_budget_settled_usd_total`)
exceeded $25 over 1h for 5m. Check (1) break down burn by `provider` label and query recent rows in
`agent_ledger`, (2) inspect active jobs and agent runs for retry loops or unexpectedly expensive
templates, (3) lower `VS_PROVIDER_MONTHLY_BUDGET_USD` or throttle offending tenants.

**BudgetCapOverage** (page): `vs_budget_overage_total` increased in the last 15m — a confirmed
provider settlement exceeded its configured job, tenant, or deployment USD cap. Check (1) query
`agent_ledger` rows whose `provider_meta` contains `cap_overage`, (2) compare reservation estimates
against actual billed USD for that provider/model, (3) increase reservation headroom multipliers or
tighten per-job caps.

**WorkerMemoryNearLimit** (warning, `deploy/server/monitoring/rules.yml`): `worker` (3000m) or
`worker-fast` (500m; 3500m combined) container memory usage (`vs_container_memory_usage_bytes /
vs_container_memory_limit_bytes`) exceeds 85% for 5m and risks an OOM kill. Check (1)
`docker stats --no-stream video-studio-worker-1 video-studio-worker-fast-1`, (2)
`docker inspect -f '{{.State.OOMKilled}}' video-studio-worker-1`, (3) inspect active concurrent
renders/effects and either raise `VS_WORKER_MEM_LIMIT` or reduce `--concurrency`. Note: deploy
the updated `deploy/server/vs-container-metrics.sh` to `/opt/video-studio/vs-container-metrics.sh`
on `HetznerVS` so `vs_containers.prom` exports the memory gauges.

## Backup / Restore

Backup the database and data volume:

```
scripts/backup.sh /path/to/destination
```

Restore from a backup directory (destructive, requires confirmation):

```
scripts/restore.sh /path/to/backup-dir --yes
```

## Local Gate

Before merging anything:

```bash
scripts/gate.sh                  # ruff, license check, migrations, full sharded pytest suite
scripts/gate.sh --shards 6       # override local shard count (default: VS_GATE_SHARDS or min(4, max(2, ncpu // 2)))
scripts/gate.sh --fast           # inner-loop tier: skips @pytest.mark.slow, @pytest.mark.render, and heavy ffmpeg/chromium/whisper files (refuses --post-status)
scripts/gate.sh --post-status    # full suite on a clean pushed HEAD; posts required GitHub "local-gate" status
scripts/gate.sh --web            # + dashboard frozen install, lint, typecheck, production build
scripts/gate.sh --docker         # + build the stack and render one real job end to end (ffprobe-checked)
scripts/gate.sh --remote         # opt-in Modal execution (VS_GATE_REMOTE defaults to 0; never auto-escalates)
```

Isolation and host-service reuse:
- **Native `.env` isolation:** `scripts/gate.sh` and `scripts/local_sharded_pytest.py` set `VS_ENV_FILE=/dev/null` and scrub ambient `VS_*` / provider-key environment variables for migrations and tests, so a developer's `.env` with live provider keys or `VS_ENV=production` stays on disk untouched and causes zero key-leak failures.
- **No Docker required when host services are up:** `scripts/gate.sh` probes host Postgres (`127.0.0.1:55432`) and host Redis (`127.0.0.1:6379`, falling back to compose `:56379`) and skips `docker compose up` completely when both are listening. Migration DB resets run via `psycopg` from `.venv` (no host `psql` binary required).
- **Per-shard isolation:** `scripts/local_sharded_pytest.py` reuses `scripts/gate_shards.py` (`split_shards`, `read_junit`) to run parallel pytest subprocesses, each with its own Postgres database (`video_studio_gate_<checkout>_s<i>`, dropped on exit), its own Redis logical DB (`1..15`, leaving DB `0` untouched), its own `TMPDIR` / `VS_CLI_CONFIG` / `VS_RESOLVE_LOCK_PATH`, and `-p no:cacheprovider`. Any shard failure, error, or `db_skips > 0` fails the gate.
- **Collection equivalence check:** `uv run python scripts/local_sharded_pytest.py --shards 4 --verify-collection` proves that the union of shard node IDs equals serial collection with zero duplicates, missing tests, or extras.

Benchmark 2026-12-12 (10-core Apple Silicon Mac, worktree on external HFS+ drive `/Volumes/GDriveODEA`, **heavy multi-agent host load 21.4–75.1** across 15+ concurrent lanes, live-key `.env` present on disk, failing `docker` stub on `PATH`, `VS_GATE_REMOTE` unset):

| mode | files | cases | passed / failed / errors / skipped / db_skips | summed shard time | wall time | parallel speedup | notes |
|---|---:|---:|---|---:|---:|---:|---|
| Serial baseline (prior Gate #4, quiet host) | 321 | ~6,200+ | 13 `.env` leak failures without wrapper | ~80m | ~80m | 1.0x | Single Python process; blocked by `.env` leaks and Docker/Modal issues |
| Full sharded `scripts/gate.sh` (`--shards 4`) | 322 | 6,380 | 6,306 / 0 / 0 / 74 / 0 | 7,853.8s (130.9m) | 2,437.6s pytest (40.6m) / 2,588s total (43.1m) | **3.22x** | Exact collection match (`6,380 == 6,380`, 0 dup/missing/extra); 0 Docker calls, 0 Modal escalations, 0 `.env` leaks; load 21.4 -> 75.1 |
| Fast tier `scripts/gate.sh --fast` (`--shards 4`) | 271 | 4,950 | 4,943 / 2* / 0 / 5 / 0 | 2,615.2s (43.6m) | 1,183.1s pytest (19.7m) | **2.21x** | 3 of 4 shards finished in 434s–525s (7.2–8.8m); *2 timeout flakes occurred at peak load 57–74 (both passed in full run) |

Under an unloaded 10-core SSD developer host (no sibling agent I/O contention), the measured 3.22x parallel speedup scales the ~80m serial baseline into ~15–25m at 4 shards (and under 15m with `--shards 6`–`8`).

## Load testing

```bash
# one API key per line (one simulated user each); never downloads media
python scripts/loadtest.py --url http://localhost:8080 --keys keys.txt --duration-s 60 --read-rps 3 --create-every-s 40
```

Exit code 1 on any 5xx or when read p95 exceeds `--max-p95-ms` (default 500).

Baseline 2026-10-21 (MacBook, Docker via OrbStack, machine under heavy unrelated load, 5 pro-plan users, 60 s):

| endpoint | requests | p50 ms | p95 ms | p99 ms | errors |
|---|---|---|---|---|---|
| GET /v1/jobs | 656 | 8.5 | 80.3 | 276.4 | 0 |
| GET /v1/jobs/{id} | 243 | 10.0 | 130.1 | 464.6 | 0 |
| POST /v1/jobs | 8 | 29.3 | 171.0 | 213.0 | 0 |

Jobs: 8 created, 7 succeeded inside the window, 1 still rendering (worker concurrency 2).

## End-to-end edge-case suite

```bash
python scripts/e2e_edge.py                # 13 API scenarios against http://localhost:8080
python scripts/e2e_edge.py --chaos        # + worker SIGKILL mid-render, Redis down, Postgres down (local only)
```

Result 2026-10-22 on the Docker stack: 13/13 API scenarios pass; chaos scenarios pass (worker crash recovers on
attempt 2 via heartbeat + reaper; Redis down -> reads 200, creates 503; Postgres down -> 503 JSON + Retry-After,
automatic recovery).

Reliability rules the suite enforces:
- A running job's worker stamps `heartbeat_at` every 15 s. Each worker re-queues RUNNING jobs whose heartbeat
  is older than 90 s (every 60 s), and they resume from their saved stages.
- The same pass sends a new broker message for QUEUED jobs no worker has touched for 10 minutes (Redis restarted, or
  the message was dropped). Log line: `re-sent N queued job(s)`. A job only waiting behind a long backlog can get one
  extra message per 10 minutes; `claim()` lets one win and the other does nothing. A job deferred at its tenant's
  concurrency limit is stamped on each retry, so it is not picked.
- `/health` is liveness; `/ready` checks Postgres, Redis, storage and the production config (see Production mode) and
  returns 503 when any of them is down or invalid.

## Celery queues, deferral limits, and dead-letter quarantine

Celery routes tasks to three distinct queues (`src/video_studio/worker.py`):

| Task pattern | Queue | Purpose |
|---|---|---|
| `video_studio.generate` | `render` | Heavy FFmpeg/director/caption/Studio render jobs |
| `video_studio.agent_*` | `fast` | Conversational agent scheduled occurrences and outcome revisions |
| `video_studio.publish_due` | `publish` | Approved YouTube / social publication uploads |

- **Production (`deploy/server/compose.prod.yaml`)**: `worker` consumes `-Q render` (`--concurrency=2`, `mem_limit: 3000m`,
  `VS_WORKER_MEM_LIMIT`) and a dedicated lightweight `worker-fast` consumes `-Q fast,publish` (`--concurrency=2`,
  `mem_limit: 500m`, `VS_WORKER_FAST_MEM_LIMIT`). Combined worker memory stays at `3500m` within the 8 GB HetznerVS
  envelope while preventing saturated render slots from starving scheduled agent runs or publishing.
- **Local dev (`compose.yaml`)**: a single `worker` consumes `-Q render,fast,publish` by default (`VS_CELERY_EAGER=true`
  continues to execute all tasks inline without a broker).
- **Bounded concurrency deferrals (`VS_JOB_DEFER_MAX_SECONDS`)**: when a tenant is at its plan's concurrency limit,
  `video_studio.generate` retries `JobDeferred` every 20 s up to `VS_JOB_DEFER_MAX_SECONDS` (default `3600` s). Once
  the deferral window is exceeded, the job fails cleanly (`detail: "deferral timeout exceeded"`,
  `error: "job timed out waiting for a tenant concurrency slot ..."`) instead of spinning forever.
- **Poison-pill dead-letter quarantine**: when a job exhausts `max_attempts()` (`VS_MAX_RETRIES + 1`) due to worker
  crashes/OOM kills, it transitions to `failed` with `quarantined: true` and structured `quarantine` metadata (exposed
  on `JobOut`, counted in Prometheus metric `video_studio_jobs_quarantined`, and audited as `job.quarantined`). Inspect
  and replay quarantined jobs through the API or CLI:

```bash
video-studio dlq list --json
video-studio dlq show <job_id> --json
video-studio dlq requeue <job_id> --reason "increased worker mem_limit" --yes --json
```

## Billing setup (Stripe test mode)

Video Studio uses its own Stripe account, never another business's. All steps use the Stripe CLI.

1. Log the CLI into the Video Studio account under its own project name:
   `stripe login --project-name video-studio`
2. Create the plan prices (idempotent; existing lookup keys are left alone). Amounts are in cents and have
   no defaults; `--dry-run` shows what would be created:
   `scripts/stripe_setup.sh --pro-cents <N> --business-cents <N>`
   The script refuses to run unless the project's account name is `Video Studio`
   (override with `VS_STRIPE_ACCOUNT_NAME`). Prices get the lookup keys `vs_pro_monthly` and
   `vs_business_monthly`, which `billing.PLAN_LOOKUP_KEYS` maps to the `pro` and `business` plans.
3. Forward webhooks to the local API and copy the printed signing secret into `VS_STRIPE_WEBHOOK_SECRET`:
   `stripe listen --project-name video-studio --forward-to localhost:8080/v1/billing/webhook`
4. Set `VS_STRIPE_SECRET_KEY` to the account's test secret key, then exercise the flow:
   `stripe trigger --project-name video-studio checkout.session.completed`

## First production renders with effects

Watch the first production renders with effects: memory and pids of the render worker must stay under its
`mem_limit` 3000m (`worker-fast` uses 500m, keeping the combined worker budget at 3500m) and `pids_limit` 2048
(`deploy/server/compose.prod.yaml`) with 2 concurrent jobs
(`--concurrency=2`). Effects add one ffmpeg input per transition, overlay and sound, so a full template uses
more memory and threads than a plain render. Submit two effects jobs at the same time, then watch:

```bash
ssh HetznerVS "docker stats --format 'table {{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.PIDs}}\t{{.CPUPerc}}' video-studio-worker-1 video-studio-worker-fast-1"
```

`MemUsage` must stay well below `2.93GiB` (3000m) on `video-studio-worker-1` (`500m` on `video-studio-worker-fast-1`)
and `PIDs` below 2048 for both renders. If either gets
close, or a job ends with an OOM kill (`docker inspect -f '{{.State.OOMKilled}}' video-studio-worker-1`),
raise `VS_WORKER_MEM_LIMIT` or remove effect layers from the template before more customers use it.

## Alembic Migration Chain

Migrations in `migrations/versions/` must always form a single linear chain (one head, no duplicate revision IDs,
strictly forward-only and backward-compatible with rollback). `tests/test_migration_heads.py` enforces the
single-head invariant without needing Postgres, and `scripts/gate.sh` verifies `uv run alembic upgrade head` and
`uv run alembic check`.

Linear merge chain for queued branches:

1. `studio_named_compositions_01` -> `film_director_manifest_01` (landed in `release/train-1`)
2. Subsequent queued migrations (e.g., `job_events_webhooks_01` -> `signup_paywall_01` -> `budget_recovery_01`)
   must update `down_revision` to the latest `main` head before merge and confirm `uv run alembic heads` outputs
   exactly one revision.

## 2K / 4K and long-video render benchmark (VS-08-013)

Plan defaults for resolution and video length (`src/video_studio/quotas.py`):

| Plan | `max_export_resolution` | `allowed_export_resolutions` | `max_video_seconds` | `max_upload_seconds` |
|---|---|---|---|---|
| `free` | `1080p` | `1080p` | 60 s (1 min) | 120 s (2 min) |
| `pro` | `1440p` (2K) | `1080p`, `1440p` | 600 s (10 min) | 900 s (15 min) |
| `business` | `2160p` (4K) | `1080p`, `1440p`, `2160p` | 1800 s (30 min) | 2400 s (40 min) |

Operators can tune or cap any plan's resolution or duration per deployment without a code change using environment variables:
`VS_MAX_EXPORT_RESOLUTION_FREE`, `VS_MAX_EXPORT_RESOLUTION_PRO`, `VS_MAX_EXPORT_RESOLUTION_BUSINESS` (`1080p` | `1440p` | `2160p`) and `VS_MAX_VIDEO_SECONDS_FREE`, `VS_MAX_VIDEO_SECONDS_PRO`, `VS_MAX_VIDEO_SECONDS_BUSINESS`.

UHD (`1440p` and `2160p`) renders in `src/video_studio/render.py` and `src/video_studio/export_formats.py` automatically switch libx264 from `-preset medium` to `-preset veryfast -tune zerolatency` (non-deterministic mode) to eliminate deep lookahead frame buffers and keep 2 concurrent 4K renders inside the `3000m` (`2.93 GiB`) worker memory limit.

### Measured benchmark (2026-12-13) and CAX21 production projection

Repeatable benchmark script:

```bash
uv run python scripts/benchmark_4k_export.py --duration-s 5 --preset vertical --resolutions 1080p,1440p,2160p --fps 30
uv run python scripts/benchmark_4k_export.py --duration-s 5 --preset landscape --resolutions 1080p,1440p,2160p --fps 30
```

Baseline measured on 10-core Apple Silicon ARM64 (`macOS-26.7.3-arm64`, Python 3.13.13, `VS_RENDER_THREADS=2`, 5.0 s timeline with procedural still + zoom-in motion + 440 Hz WAV audio + burned-in caption, ffprobe-verified H.264 `yuv420p` + AAC 44.1 kHz stereo, 0 ms duration drift):

| Preset | Tier | Dimensions | Encoder preset | Wall (5 s) | RT factor | vs 1080p | Output size / bitrate | Peak child RSS | CAX21 proj. 60 s* | CAX21 proj. 10 min* | CAX21 proj. 30 min* |
|---|---|---|---|---:|---:|---:|---|---:|---:|---:|---:|
| `vertical` (9:16) | `1080p` | 1080×1920 | `medium` | 7.64 s | 1.53× | 1.00× | 0.74 MB / 1.24 Mbps | 500.6 MB | 4.0–7.0 min | 40–70 min | 120–210 min |
| `vertical` (9:16) | `1440p` (2K) | 1440×2560 | `veryfast` + `zerolatency` | 6.30 s | 1.26× | 0.82× | 2.26 MB / 3.79 Mbps | 500.6 MB | 3.3–5.7 min | 33–57 min | 98–172 min |
| `vertical` (9:16) | `2160p` (4K) | 2160×3840 | `veryfast` + `zerolatency` | 13.11 s | 2.62× | 1.72× | 3.08 MB / 5.17 Mbps | 856.4 MB | 6.9–12.0 min | 69–120 min | 206–361 min |
| `landscape` (16:9) | `1080p` | 1920×1080 | `medium` | 7.09 s | 1.42× | 1.00× | 0.92 MB / 1.55 Mbps | 501.8 MB | 4.0–7.0 min | 40–70 min | 120–210 min |
| `landscape` (16:9) | `1440p` (2K) | 2560×1440 | `veryfast` + `zerolatency` | 6.86 s | 1.37× | 0.97× | 2.85 MB / 4.78 Mbps | 501.8 MB | 3.9–6.8 min | 39–68 min | 116–204 min |
| `landscape` (16:9) | `2160p` (4K) | 3840×2160 | `veryfast` + `zerolatency` | 14.05 s | 2.81× | 1.98× | 4.34 MB / 7.29 Mbps | 823.4 MB | 7.9–13.9 min | 79–139 min | 238–416 min |

\*CAX21 projections scale the observed production Hetzner CAX21 (4 vCPU Ampere ARM64, 8 GB RAM, `worker` container `mem_limit: 3000m`, `--concurrency=2`) 1080p baseline of **4–7 min per 60 s video** by the measured ARM64 resolution ratios above.

### Production sizing and verification on `HetznerVS`

- **Memory**: peak child RSS at 4K stays at ~823–856 MB with `veryfast` + `zerolatency`, so 2 concurrent 4K renders (~1.7 GB) fit inside `worker` `mem_limit: 3000m` (`2.93 GiB`).
- **CPU / Wall time**: on a 4-vCPU CAX21, 1–5 min 4K exports finish in ~7–70 min, whereas 30-min 4K exports take an estimated 3.4–6.9 h (Celery's soft limit scales automatically with `max(plan.max_video_seconds)` to 8 h at 30 min). For frequent 10–30 min 4K workloads, upgrade the render node to Hetzner CAX31/CAX41 (8–16 vCPU) or a GPU worker (`h264_nvenc`), or temporarily cap CAX21 via `VS_MAX_EXPORT_RESOLUTION_BUSINESS=1440p` / `VS_MAX_VIDEO_SECONDS_BUSINESS=600` until the larger host is provisioned.
- **Post-deploy production measurement**: after deploying to `HetznerVS`, record live CAX21 timings directly inside the render worker container and update the table above:

```bash
ssh HetznerVS "docker compose -f /opt/video-studio/compose.prod.yaml exec -T worker python /app/scripts/benchmark_4k_export.py --duration-s 5 --preset vertical --json"
```
