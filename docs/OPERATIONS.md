# Operations Runbook

## Production mode (VS_ENV)

`VS_ENV` is `development` (default), `staging` or `production`. With `VS_ENV=production` the API refuses to start,
naming every bad setting in one error:

- `VS_SIGNING_SECRET` must be at least 32 characters.
- `VS_PUBLIC_BASE_URL` must be https and must not be localhost or a loopback address.
- `VS_METRICS_TOKEN` must be set.
- `VS_STRIPE_WEBHOOK_SECRET` must be set when `VS_STRIPE_SECRET_KEY` is set.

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

```
scripts/gate.sh          # ruff, dependency license check, full pytest suite
scripts/gate.sh --web    # + dashboard frozen install, lint, typecheck, production build
scripts/gate.sh --docker # + build the stack and render one real job end to end (ffprobe-checked)
```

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
