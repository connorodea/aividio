# Production Readiness Audit

> Audit date: 2026-09-22 · branch `feature/filmfusion-unified-cli` @ `be342ae`+ · auditor: Codex (prod-readiness-auditor)

## 1. Executive Verdict

**Verdict: NOT PRODUCTION READY**

**Confidence: High** (all findings below are grounded in files read during this audit)

This is a technically impressive, well-tested **pipeline** with an immature **product** around it. The core video engine (root scripts) is solid, verified, and guarded by thoughtful policy controls. The aividio application layer (CLI + FastAPI dashboard + REST API) is well-structured but is not safe to expose publicly: the entire web dashboard has **zero authentication**, JWT/secret defaults are insecure with no fail-fast, billing is catalog-only with no plan enforcement, the REST API has no test coverage, and only the root-scripts half runs in CI. The engine could ship as an internal/operator tool tomorrow; the web product cannot.

## 2. Repository Summary

- **Product type:** faceless YouTube video production platform (pipeline + SaaS app layer)
- **Stack:** Python 3.11+ (root: standalone scripts; app: Typer CLI, FastAPI, SQLAlchemy 2, Jinja2+HTMX+Alpine dashboard, pydantic-settings); Next.js scaffold frontend (mostly unused)
- **Frontend:** aividio/frontend — generated Next.js scaffold named "my-project"; real UI is the server-rendered Jinja dashboard
- **Backend:** root `pipeline.py` + 10 stage scripts; aividio `create_app()` (web/app.py) + `worker` (queue/worker.py)
- **Database:** SQLite (dev) / PostgreSQL (prod, psycopg2); SQLAlchemy repos; **no Alembic revisions** (create-all only)
- **Auth:** JWT (access 15m / refresh 7d, bcrypt, hashed refresh tokens) on REST API v1 + auth routes; API keys (X-API-Key, SHA-256-hashed) for programmatic access; **dashboard unauthenticated**
- **Payments:** Stripe service with webhook signature verification; plans catalog exists; **no checkout flow / no plan-limit enforcement**
- **Third-party integrations:** Anthropic/OpenAI/Fireworks/OpenRouter (LLM), Deepgram/ElevenLabs/Kokoro/Piper (TTS), Pexels/Pixabay (media), YouTube Data API v3 (publish), TypeSafe (Jev), Stripe
- **Deployment:** Dockerfile + docker-compose (web+worker+redis), systemd units + deploy.sh/rollback.sh in aividio/deploy/
- **Testing:** root pytest 243 tests / 91% (85% gate) — CI on main; aividio pytest 172 tests — **no CI, no coverage gate, zero api/v1 tests**
- **CI/CD:** single workflow (`.github/workflows/tests.yml`) — root scripts only, Python 3.13, requirements-dev.txt

## 3. Launch Blockers

| Severity | Category | File(s) | Issue | Why It Matters | Fix | Effort |
|---|---|---|---|---|---|---|
| P0 | Security / Auth | `aividio/src/aividio/web/routes/*.py`, `web/app.py:70-82` | The entire dashboard (videos, channels, jobs, analytics, content, schedule, notifications, voices) has **no auth dependency** — every page is public | Anyone can view/trigger jobs, read channel configs, and enqueue renders (`POST /videos/new` calls `enqueue_video`); abuse = runaway LLM/TTS/API spend | Require `require_active_user` on all web routers; redirect unauthenticated to login | M |
| P0 | Security | `aividio/src/aividio/config/settings.py:50,92` | `secret_key` and `jwt_secret` default to `"change-me-in-production…"` with **no startup fail-fast** | Deploying without env overrides makes every JWT forgeable — total auth bypass | Raise at startup if defaults detected outside dev mode | XS |

## 4. High-Priority Pre-Launch Issues

| Severity | Category | File(s) | Issue | Why It Matters | Fix | Effort |
|---|---|---|---|---|---|---|
| P1 | Payments | `aividio/src/aividio/billing/plans.py` | Plans catalog exists but `videos_per_month` / `max_duration_min` / watermark tiers are **never enforced**; no checkout flow | The business cannot make money; free tier can't be differentiated | Enforce limits in `enqueue_video`; wire Stripe Checkout + portal | M |
| P1 | Testing | `aividio/tests/` (no `test_api/`) | Zero tests for `api/v1/*` endpoints (auth, videos, jobs, billing, webhooks) | The versioned API is the public surface — completely unverified | TestClient suites per router incl. auth + error paths | M |
| P1 | CI/CD | `.github/workflows/tests.yml` | CI runs root tests only; aividio (172 tests) never runs in CI | Regressions in the app layer ship silently | Add aividio job (ruff + pytest + mypy-on-changed) | S |
| P1 | Security | `aividio/src/aividio/web/app.py:44-56` | CORS allow_origins includes dev origins (`localhost:3000/3002`) in the production config | Over-permissive cross-origin surface | Drive origins from settings per environment | XS |
| P1 | Reliability | `aividio/src/aividio/queue/worker.py` | Single poller, no job retry/backoff, no dead-letter; in-memory rate limiters (`auth/rate_limit.py`, `api/auth.py`) are per-process | Transient failures strand jobs; multi-worker deployments get divergent rate-limit state | Job retries + backoff, Redis-backed limiter (redis already in compose) | M |
| P1 | Security | `aividio/src/aividio/web/templates/*.html` | HTMX partials render DB content; no content-security-policy; auth pages use raw forms | XSS surface on stored content (titles/descriptions from LLM output) | Jinja auto-escape is on (verify), add CSP + CSRF on state-changing HTML forms | M |
| P1 | Compliance | (absent) | No privacy policy, terms, or data-deletion flow; user emails stored plaintext in `models/user.py` | YouTube ToS scrutiny of automation + GDPR basics | Add `/privacy`, `/terms`, account deletion/export; legal review | S |

## 5. Medium-Priority Issues

**Architecture**
- `dashboard.py:33-34` counts rows by loading them (`len(list_all(limit=1000))`) — `SELECT count(*)` instead (perf).
- Dashboard N+1: `dashboard.py:27-29` loads videos/jobs without relationship loading, while `templates/dashboard.html:153` accesses `video.channel.name` per row → one query per video/job (perf).
- `web/routes/videos.py` closes the DB session before Jinja renders (template response is lazy) — any lazy-load in a template raises `DetachedInstanceError`; only works today because templates use pre-loaded columns (fragile pattern; use selectinload or render-safe DTOs).

**Deployment / Config**
- `docker-compose.yml` runs `redis` and `depends_on: redis`, but **nothing in `queue/` imports redis** (`use_redis` setting is dead) — misleading topology; either wire RQ/redis or drop it.
- `alembic.ini` hardcodes `sqlite:///data/aividio.db`; `migrations/versions/` has no revisions; prod relies on `init_db()` create-all → schema drift risk with zero migration path (DB).
- `Dockerfile` does `pip install -e .` which pulls the git dep `jev-ultrafast @ git+https://github.com/connorodea/jev-ultrafast.git` (unpinned) — non-reproducible builds + supply-chain exposure (deps).
- `aividio/frontend` is a generated scaffold ("my-project") that `deploy.sh:67` builds but `create_app` never serves — half-wired dead weight (arch).

**Performance**
- Tailwind via CDN (runtime JIT) in `templates/base.html:9` — fine for internal dashboard, wrong for public production (perf).
- `openai-whisper` is a heavyweight dependency in the default install though only the `whisperx` caption source needs it (deps).

## 6. Low-Priority Cleanup

- Root scripts carry pre-existing lint debt (ruff default rules: ~60 findings incl. `DTZ011/DTZ005` in `script_gen.py`, `voice_gen.py:254` F541) — no ruff config at root.
- `templating.py` legacy-compat shim (starlette old-signature) could be retired once all routes move to the new call shape.
- Unused `aividio/frontend` scaffold, `assets/` demo files, `channels/e2e-test` fixture channel left in tree.
- `docs/` consolidation notes could absorb the API review (see next section).

## 7. Security Findings

- **No exposed secrets found in git** — `.env`/`aividio/.env` gitignored (`.gitignore:2-4`, `aividio/.gitignore:11`); OAuth tokens cached under `channels/*/state/` which is gitignored (`.gitignore:24`); publish.py never logs tokens. Verified.
- **P0** dashboard unauthenticated (above). **P0** insecure JWT defaults without fail-fast (above).
- **Positive:** bcrypt password hashing (`auth/password.py`), refresh tokens stored SHA-256-hashed (`auth/routes.py:53-66`), API keys hashed at rest (`api/auth.py:_hash_key`), Stripe webhook signature verification (`billing/stripe_service.py:132-142`), HMAC outbound webhook signing (`api/webhooks.py:39-40`), rate limiter on auth routes, guardrails force private publishing (`publish.py:1-18`).
- **P1** dev CORS origins in prod config; missing CSP/CSRF on HTML forms; no HTTPS enforcement layer in app (assume reverse proxy — document it).
- **P2** in-memory rate limiting is per-process (documented in `auth/rate_limit.py:1-4`); jitter-free job polling can thundering-herd the DB at low intervals.
- **Dependency risk:** unpinned git dependency `jev-ultrafast` in `aividio/pyproject.toml:78`; Next.js scaffold with many Radix packages unused by the served product.

## 8. Testing Gaps

| Workflow | Current Coverage | Risk | Recommended Test |
|---|---|---|---|
| REST API v1 (videos/channels/jobs/generate/publish/webhooks/agent) | **None** (`aividio/tests` has no api suite) | Public API breaks silently | TestClient per router: 200s, 401s, 404s, validation 422s, pagination |
| Web dashboard auth | None (routes unauthenticated today) | Post-auth-fix regressions | Login-gated access tests for every page |
| Billing/Stripe | None | Money flows unverified | Webhook signature tests, plan-limit enforcement tests |
| Worker job lifecycle | None | Stranded/failed jobs invisible | Worker unit tests: claim → execute → fail paths, retry policy |
| OAuth YouTube publish | `publish.py` marked `pragma: no cover` | Upload path unverified in CI | Mocked `googleapiclient` upload + privacy-forcing tests |
| LLM provider paths | Good (root + aividio factories mocked) | Provider drift | Live smoke against Fireworks (cheap) as a nightly, not CI |
| Root engine regression | Good (243 tests, 91%) | Engine changes | Keep 85% gate; add `pipeline.py` end-to-end with `--dummy-broll` on the e2e-test channel |

## 9. Deployment Readiness

- **Can it build?** Yes — `aividio/Dockerfile` builds (root venv + `pip install -e .`).
- **Can it run locally?** Yes — verified this session (`serve start`, full e2e pipeline to a valid mp4).
- **Can it deploy?** Conditionally — docker-compose + systemd units + `deploy.sh`/`rollback.sh` exist; but redis is unwired, frontend scaffold is built but not served, and env requirements (esp. secret overrides) are not enforced.
- **Are env vars documented?** Partially — `aividio/.env.example` is comprehensive; root `.env.example` minimal; **no production runbook naming mandatory overrides**.
- **Are migrations safe?** **No** — no migration revisions; `init_db()` create-all in the app path; schema changes = manual surgery.
- **Is rollback defined?** Partially — `aividio/deploy/rollback.sh` exists; not exercised by CI.
- **Are health checks present?** Yes — `GET /health` (web/app.py:59-61) and `api/v1/health`; used by deploy scripts. No DB-ping or worker-heartbeat depth.

## 10. Observability Readiness

- **Logging:** structured-ish via `aividio/utils/logging.py` (setup_logging in CLI entry points); root scripts print-plain.
- **Error tracking:** none (no Sentry/otel hooks) — **gaps invisible in prod**.
- **Metrics:** `analytics/tracker.py` records usage/cost events to DB — good primitive, no dashboards for operators (the web analytics pages exist but unauthenticated + human-only).
- **Alerts:** none (cost budget setting exists, no notifier wired to it).
- **Audit logs:** none (no admin action trail).
- **Health checks:** basic liveness only.

## 11. Production Readiness Scorecard

| Area | Score | Notes |
|---|---:|---|
| Product completeness | 4 | Engine complete; SaaS layer catalog-only (billing/enforcement missing) |
| Security | 3 | P0 dashboard auth + JWT defaults drag hard; solid crypto primitives elsewhere |
| Architecture | 7 | Clean layering, file-handoff contract, provider factories; N+1 + no-migrations |
| Testing | 6 | Engine excellent; app layer + API + billing untested; CI covers only root |
| Deployment | 5 | Containers + scripts exist; unwired redis, unserved frontend, no migrations |
| Observability | 3 | No error tracking, no alerts, no audit trail |
| Reliability | 5 | Worker handles failures but no retry/DLQ; single-instance assumptions |
| Performance | 6 | ffmpeg render fast; dashboard N+1, CDN Tailwind, count-by-loading |
| Documentation | 7 | CLAUDE.md + CONSOLIDATION + new openwiki are strong; ops runbook thin |
| Maintainability | 7 | Conventional commits, TDD culture, single LLM switch point |

**Overall score: 53/100**

## 12. Recommended Launch Plan

### Must Fix Before Launch
1. Authenticate the dashboard: `require_active_user` on every web router + login redirect.
2. Fail-fast on default `secret_key`/`jwt_secret` in non-dev mode.
3. Enforce plan limits (`videos_per_month`, `max_duration_min`) in `enqueue_video`.
4. Environment-scoped CORS origins.
5. Add aividio to CI (ruff + pytest).

### Should Fix Before Launch
6. API v1 test suite (auth + happy/error paths).
7. Alembic migration baseline + remove `init_db()` from the prod boot path.
8. Job retries + backoff; move rate limiters to Redis (already in compose) or document single-instance.
9. CSP headers + CSRF tokens on HTML forms.
10. Wire error tracking (Sentry or equivalent) + cost-budget alert.

### Can Ship After Launch
11. Selectinload/count(*) query fixes; static Tailwind build; retire frontend scaffold.
12. Privacy/Terms pages, account deletion/export (needs legal review regardless).
13. Pin `jev-ultrafast` to a commit; slim `openai-whisper` into an extra.
14. Operator runbook (env matrix, rollback drill, backup/restore for `data/` + `channels/*/state/`).

## 13. 7-Day Execution Plan

### Day 1 — Close the P0s
- Add `require_active_user` deps to all web routers; login redirect; verify with Playwright walk
- Startup fail-fast for default secrets; tests for both

### Day 2 — Billing reality
- Enforce `videos_per_month`/`max_duration_min` in `enqueue_video`; unit tests
- Scope Stripe Checkout wiring (or explicitly decide launch-without-billing)

### Day 3 — CI + API tests
- Extend `.github/workflows/tests.yml` with an aividio job
- TestClient suites for `api/v1/videos|channels|jobs|generate` incl. 401/422 paths

### Day 4 — Data layer
- Alembic baseline migration; switch prod boot to `alembic upgrade head`; rollback dry-run
- selectinload + count(*) fixes on dashboard route; template lazy-load guard test

### Day 5 — Reliability + hardening
- Worker retry/backoff + failed-job requeue; tests
- CSP + CSRF on forms; CORS per environment

### Day 6 — Observability + ops
- Error-tracking hookup + alert on monthly-budget threshold
- Operator runbook: env matrix, backup/restore, healthcheck expectations

### Day 7 — Verification sweep
- Full gates: root pytest (85% gate), aividio pytest, ruff, mypy-on-touched
- Fresh docker-compose deploy on a clean VM, run the e2e-test channel end-to-end, validate with ffprobe
- Re-run this audit; score must clear 75/100 before any public URL

## 14. Final CTO Recommendation

**Do not ship the web product publicly today.** The two P0s (unauthenticated dashboard, forgeable-JWT defaults) are trivial to exploit and catastrophic to expose. But the engine is genuinely production-grade for internal/operator use — and the fix curve is short: P0s are one focused day, P1s are a week.

**Recommendation:**
1. Fix the two P0s this week and keep everything private/operator-only (guardrails already force private YouTube publishing — extend that mindset to the dashboard).
2. Ship v1 as an **invite-only/internal tool** (auth-gated, single instance, Redis optional) while the P1s land.
3. Do not put a public signup page or payment flow in front of users until billing enforcement + API tests + migration story exist.
4. Unacceptable risks today: public dashboard, default JWT secrets, unenforced plan limits, unverified API surface.
5. Smallest safe launch path: auth-gate the dashboard → env fail-fast → aividio in CI → deploy via docker-compose on one box behind a TLS reverse proxy → operate with the systemd units + `/health` checks → open API access only to keyed partners.
