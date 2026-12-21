# Persistent Budget Reservations and Crash Recovery

This document describes the P0 Budget/recovery layer for paid video-production providers (Replicate, fal.ai, OpenRouter research/director).

## What was reused (no parallel cost system)

Instead of introducing a second cost ledger or parallel accounting system, this slice extends the existing infrastructure:

- **`agent_ledger` table (`src/video_studio/db.py`, `AgentLedgerEntry`)**: Extended via Alembic migration `migrations/versions/budget_recovery_01.py` with `entry_kind` (`"agent"` default for existing Claude rows, `"provider"` for job/director/media spend), `job_id`, `provider`, `operation`, `idempotency_key`, `input_hash`, `provider_request_id`, `provider_meta`, `attempts`, and `updated_at`, plus a tenant-scoped partial unique index `uq_agent_ledger_tenant_idempotency` on `(tenant_id, idempotency_key)` where `idempotency_key IS NOT NULL`.
- **`src/video_studio/agent/budget.py` and `src/video_studio/agent/costs.py`**: Reused `MICROS` (millionths of a dollar), `month_start`, `month_range`, and `ReconcileRefused`. Filtered existing Claude agent sums on `entry_kind == "agent"` so agent and provider rows coexist in one table without cross-contaminating Claude caps.
- **`CostBudget` (`src/video_studio/providers/budget.py`)**: Extended in place to support DB-backed atomic reservations, request ID recording, settlement, release, unknown-outcome marking, and provider reconciliation when `tenant_id` is supplied (while remaining backward-compatible in standalone unit tests without a DB).
- **Existing provider & director state**: Wired `ReplicateClient`/`ReplicateImageProvider`/`ReplicateVideoProvider` (`src/video_studio/providers/replicate.py`), `FalClient`/`FalImageProvider`/`FalVideoProvider` (`src/video_studio/providers/fal.py`), `research.llm.Budget`/`Usage`/`OpenRouterChat` (`src/video_studio/research/llm.py`), `director.llm.Director` (`src/video_studio/director/llm.py`), `director.runner.run_director` (`src/video_studio/director/runner.py`), `pipeline.py`, and `jobs.py`.

## Concurrency & Cap Enforcement

Every persistent `CostBudget.reserve()` call executes inside a single PostgreSQL transaction:

1. Acquires deterministic transaction-scoped locks (`pg_advisory_xact_lock` on deployment when a global cap is configured, then per-tenant advisory lock, then `SELECT ... FOR UPDATE` on `tenants` and `jobs` rows) so deadlocks are impossible and concurrent workers are strictly serialized.
2. Computes current spend directly from `agent_ledger` (never from in-memory counters): `settled` rows contribute `actual_micros`, `released` rows contribute `0`, and `reserved`/`uncertain` rows contribute `reserved_micros` (fail-closed).
3. Enforces aggregate per-job (`VS_REPLICATE_MAX_USD_PER_JOB`, `VS_FAL_MAX_USD_PER_JOB`, `VS_DIRECTOR_MAX_USD_PER_JOB`, `VS_RESEARCH_MAX_USD_PER_JOB`), per-tenant monthly (`VS_PROVIDER_TENANT_MONTHLY_BUDGET_USD`), and optional deployment monthly (`VS_PROVIDER_MONTHLY_BUDGET_USD`) caps atomically before inserting the `reserved` row.

## Crash Recovery, Retries, and Reconciliation

- **Interrupted dispatch without an ID**: OpenRouter and Replicate retain the full reservation as `uncertain`. A timeout or server error does not prove the provider rejected the call. A restarted worker also marks a reused `reserved` row without a recoverable reply as uncertain. It stops before a second POST. An operator must confirm the cost, or confirm no charge and release the reservation. No automatic retry allowance applies to an unknown dispatch.
- **Crash after provider dispatch before settlement**: `record_request()` commits `provider_request_id` (and status/result URLs) immediately when the provider accepts the request. On restart, calling the provider with the same `idempotency_key` finds the existing row and polls/reconciles the existing `provider_request_id` instead of issuing a second `POST`, settling the single ledger entry once.
- **Unknown outcome without a provider request ID**: marked `uncertain` so `reserved_micros` continues counting fail-closed against caps until reconciled via `POST /v1/budget/reservations/{id}/reconcile` or `video-studio budget reconcile`.

## Tenant Isolation

- All caps, idempotency keys (`uq_agent_ledger_tenant_idempotency`), queries, and reconciliation routes are strictly scoped to `tenant_id`.
- Another tenant's reservation returns `404` on both `GET` and `POST .../reconcile`.


## OpenRouter research and director calls

`build_providers` gives research a job- and tenant-scoped `CostBudget`. Each OpenRouter HTTP call reserves
before dispatch; research uses a conservative $0.05 estimate, and the director passes its per-role estimate.
Corrective JSON retries have separate reservations and keys derived from their complete messages, model and
temperature. The key is sent in `Idempotency-Key`; safety does not depend on provider support for that header.

Header response IDs are committed before body parsing. Body generation IDs are committed before reading
completion content or usage. Confirmed cost and raw content are committed before schema validation. A restart
replays the content without another paid call, including when spend exactly equals the cap. Missing cost,
malformed responses, transport failures and server errors keep their reservation charged for reconciliation.
Definitive HTTP rejections release it; a new attempt can then reserve the same row again.

## Restart reconciliation

`jobs._execute` calls `reconcile_job_entries` before `run_pipeline`. It selects only this tenant and job's
uncertain entries and reserved entries older than `VS_PROVIDER_RESERVATION_STALE_SECONDS` (default 600 s).
Live reservations are not probed. The worker reads an existing Replicate prediction, resumes an existing fal
request using saved URLs, or reads OpenRouter generation cost. It never creates work during recovery.
An unsupported or unconfirmed result stops the job and keeps the reservation charged.

OpenRouter generation statistics recover billing, not a lost completion. If no reply was committed before
a crash, cost can be reconciled, but the worker will not regenerate the missing reply automatically. Use
`video-studio budget list --state uncertain --json` and verify provider records before an operator correction.

## Estimate overages and storage requirements

A provider can report an actual cost above the reservation estimate (`actual_usd > reserved_usd`). Under
`_lock_scope`, `CostBudget.settle()` checks every configured cap scope (`job`, `tenant`, `deployment`), records the
full actual charge (preserving accurate ledger totals so subsequent `reserve()` / `can_afford()` calls see the
exhausted cap immediately and `budget_summary()` reports `remaining_tenant_usd == 0.0`), persists structured overage
details (`cap_overage`, `cap_scope`, `cap_scopes`, `overage_usd`, `cap_overages`, `cap_exhausted`, and
`tenant_cap_exhausted` / `deployment_cap_exhausted`) in `provider_meta`, logs an error, emits a
`budget.settlement_overage` audit record on `video_studio.audit`, and increments the Prometheus counters
`provider_budget_overages_total{scope,provider}` and `provider_budget_overage_usd_total{scope,provider}` exposed on
`/metrics`.

`_lock_scope()` fails closed with `BudgetConfigurationError` (a non-retryable `ProviderError`) whenever tenant or
deployment caps are enabled on any non-PostgreSQL SQLAlchemy dialect (e.g., SQLite), covering both `reserve()` and
`settle()`. Non-PostgreSQL dialects are permitted only when tenant and deployment caps are explicitly disabled
(`None`) for isolated unit tests.

Historical `budget_summary()` queries compute `remaining_tenant_usd` from the requested `month` across all jobs for
the tenant (bounded `[start, end)` in UTC) rather than the current calendar month.

## Replicate retry guarantee audit (2026-12-12)

The [official Replicate HTTP API reference](https://replicate.com/docs/reference/http) documents creating predictions
(`POST /v1/predictions`, `POST /v1/models/{owner}/{name}/predictions`) and retrieving a prediction by ID
(`GET /v1/predictions/{id}`), while Replicate's idempotency documentation covers consumer webhook handlers rather than
server-side `Idempotency-Key` deduplication on prediction creation. This verification used public documentation only,
with zero live paid API calls.

Accordingly, `ReplicateClient` sends `Idempotency-Key` solely as a best-effort trace header and never relies on it to
re-POST safely: any pre-prediction-ID timeout (`ReadTimeout` / `ConnectTimeout`), 5xx, malformed JSON, missing `id` on
a 2xx response, or worker crash marks the reservation `uncertain` (retaining `reserved_micros` fail-closed and recording
`dispatch_error` in `provider_meta`) and refuses a second POST until reconciled. Saved prediction IDs use GET recovery.
No upstream code or assets were added.
