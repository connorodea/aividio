# Operations Runbook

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

The token file (`metrics_token`, one line) is only needed when `VS_METRICS_TOKEN` is set on the API: mount it and
uncomment the `authorization:` block in `deploy/prometheus/prometheus.yml`.
line from `prometheus.yml` if `/metrics` is unauthenticated. UI: http://127.0.0.1:9090 (alerts at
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
scripts/gate.sh --web    # + dashboard frozen install, typecheck, production build
scripts/gate.sh --docker # + build the stack and render one real job end to end (ffprobe-checked)
```
