# Threat model (VS-01-004)

Scope: the `video_studio` system as built (see `docs/ARCHITECTURE.md`). STRIDE per component across the
trust boundaries below. For each threat: scenario, existing control (with the file/function that
implements it — only controls visible in this codebase), residual risk, and a follow-up.

## Trust boundaries

```
[Internet] ──HTTPS──> [API (api.py)]          TB-1: unauthenticated clients -> API
[API] ──────SQL──────> [Postgres]             TB-2: API/worker -> DB (docker network)
[API] ──enqueue──────> [Redis/Celery] ──────> [Worker (jobs.py)]   TB-3: Redis broker -> worker
[Worker] ────────────> [renderer / ffmpeg subprocess]             TB-4: worker -> OS processes
[Worker] ──HTTPS──> [OpenRouter / Pexels / TTS sidecar]           TB-5: worker -> external providers
[Worker] ──────────> [<data_dir> files] / [S3]                    TB-6: worker -> storage
[Client] ──signed URL──> [/v1/media/<token>] -> files              TB-7: bearer of token -> media bytes
[Dashboard] ─────────> [API]                                    TB-8: Next.js UI -> API (planned)
```

## Data classification

| Data | Class | Handling |
|---|---|---|
| API keys | Secret | Only SHA-256 hashes stored (`db.py: hash_key`); raw key shown once at creation (`db.py: create_tenant`). |
| Signing secret / metrics token | Secret | Config settings (`config.get_settings`); never logged. |
| Job topics, scripts | Customer confidential | Stored in Postgres and job JSON artifacts; appear in job listings only for the owning tenant (`api.py: list_jobs` filters `tenant_id`). |
| Generated media (output.mp4 etc.) | Customer confidential | Downloadable only by signed URL binding tenant+job+file+expiry (`storage.py: sign/verify`). |
| Audit/metric events | Internal | `observability.audit` / `render_prometheus`. |

## STRIDE per component

### 1. API (`src/video_studio/api.py`)

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| Spoofing | Attacker guesses/brute-forces a bearer key | 256-bit `secrets.token_urlsafe(32)` keys (`db.py: create_tenant`); lookup is hash equality on `key_hash` | No per-key rate limit or lockout on `/v1/*`; constant-time DB lookup is not a rate limiter | Per-key rate limiting + failed-auth counters (top-10 #1) |
| Tampering | Tenant A requests tenant B's job | Every job query filters `Job.tenant_id == tenant_id` (`api.py: current_tenant`, `_owned_job`, `list_jobs`, `get_batch`) | None visible for reads; revoke latency after key compromise | Re-authn on download link issuance for high-value files |
| Repudiation | Tenant denies creating jobs | `audit("job.created", ...)` and `job.cancel_requested` events (`api.py`); idempotency keys recorded | Audit stream not tamper-evident, retention unbounded/unspecified | Ship audit events to append-only sink |
| Info disclosure | Media URLs leaked and replayed | HMAC tokens bind tenant+job+filename+expiry, constant-time MAC compare (`storage.py: sign/verify`) | Tokens valid until expiry, no revocation; filenames limited to `DOWNLOADABLE` | Short TTLs by default; add per-job token revocation list |
| DoS | Batch of 50 topics × many requests | `MAX_BATCH = 50` and topic length bounds (`api.py: BatchCreate`) | `/v1/jobs` has no rate limit; quota check (`usage.admit`) runs before job insert but batch path checks only monthly seconds | Rate limiting per key (#1) |
| Elevation | Path traversal via media filename | `verify` rejects any name not in `DOWNLOADABLE` (`storage.py`); `job_dir` interpolates only UUIDs | UUID strings not re-validated post-parse — low risk | None urgent |

### 2. Worker / job runner (`jobs.py`, `pipeline.py`)

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| DoS / crash-loop | Worker OOM mid-render | `acks_late` + `reject_on_worker_lost` redeliver; resumable stages skip existing artifacts (ARCHITECTURE.md) | No CPU/RAM cap on the container beyond compose defaults | ffmpeg resource limits (cgroup/`ulimit`) (#4) |
| Tampering | Prompt injection via topic: topic text reaches the LLM (OpenRouter) | `JobCreate` normalizes and bounds topic length (`api.py: _clean`) | A crafted topic can steer the generated script (brand-impersonation, disallowed-content nudging); no output filter on script text | Prompt-injection mitigations + content policy filter (#5) |
| Info disclosure | Provider responses embed secrets/logs | Providers raise `ProviderError`; nothing logged verbatim is claimed — logging config is `configure_logging` only | Unreviewed log lines may carry topics/scripts | Log scrubbing pass + topic allowlist of PII patterns |
| Repudiation | Stage claims done without artifact | Artifacts written atomically per stage; timeline records sha256 per asset (ARCHITECTURE.md) | No signature over `timeline.json` | Sign timeline with the signing secret and verify before render |
| DoS | Cancellation ignored | Cooperative cancel checked before every stage (ARCHITECTURE.md) | Long ffmpeg segments unbounded mid-stage | Stage-level timeout + kill (#4) |

### 3. Renderer / ffmpeg subprocesses

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| Tampering/EoP | Malformed media (from Pexels or procedural) hits ffmpeg CVEs | Render reads only timeline-listed assets with sha256 provenance (ARCHITECTURE.md) | ffmpeg runs as the worker's user with full network; no sandbox | Run ffmpeg in a gVisor/`--cap-drop=ALL` container, no network namespace (#4) |
| DoS | Decode of a 10 GB "image" exhausts disk/CPU | Output verification (`render.py` ffprobe checks) bounds the *output*, not input | Unbounded input decode time/space | Input size/duration caps pre-decode (#4) |
| Spoofing | Wrong file rendered | Timeline validation rejects unknown assets and out-of-range items (ARCHITECTURE.md) | Files on disk mutable between validation and render | Verify sha256 at render time, not just record |

### 4. Postgres

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| Spoofing | Stolen DB creds pivot to all tenants | Creds only in `compose.yaml`/env; API keys still useless (hash-only) | Single DB role with full read incl. topics/scripts | Separate read-only role for metrics; least-privilege roles |
| DoS | Connection exhaustion | `pool_pre_ping` (`db.py: get_engine`) | No pool cap / query timeout visible | Set pool size + statement timeout |

### 5. Redis / Celery broker

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| Spoofing | Anyone on the network enqueues/cancels jobs | None visible: `redis://redis:6379/0` with no password (compose.yaml) | Full broker write access from any container on the network | Redis AUTH + TLS or broker ACL (#2) |
| Tampering | Forged task message injects arbitrary job_id | Worker presumably treats job_id as a UUID key; queue access = code execution risk | Task payload not authenticated | Broker auth (#2) |
| DoS | Queue flooded | Quota admission (`api.py: admit`) rejects over-quota jobs before enqueue | Rejected jobs still hit DB; queue has no depth cap | Queue depth alerting |

### 6. Object storage / signed URLs

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| Info disclosure | Presigned S3 URL over-scoped | Local path signs a closed filename set (`storage.py: sign`); S3 path presigns `object_key(tenant, job, name)` from `DOWNLOADABLE` (`api.py: job_files`) | S3 URLs carry no content-type/attachment enforcement; bucket policy unreviewed | Restrict bucket to private + verify key scheme per file |
| SSRF | Worker fetches attacker-chosen URL (provider media) | Media URLs come from the provider response, not the request body | Provider-compromised or injected URL could point at 169.254.169.254 / internal hosts | Egress allowlist for provider fetches (#3) |
| Replay | URL shared publicly | Expiry embedded and checked (`storage.py: verify`) | Long TTLs; no per-download cap | Short TTL + optional one-time tokens |

### 7. Next.js dashboard (planned)

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| Spoofing | Dashboard session vs API key confusion | None built yet | Whole surface is residual | Same-origin sessions, CSRF tokens, no key display after creation |
| XSS | Generated captions/scripts rendered in UI | None yet | Caption text is customer content shown back to them only | Escape at render; CSP |

### 8. TTS sidecar (`services/kokoro_tts`, separate process)

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| License/EoP | GPL phonemizer imported in-process | Sidecar is its own uv project; test asserts main process never imports it (P0_LICENSE_AUDIT.md) | Sidecar accepts whatever text worker sends | Keep interface text-only; no file paths over the boundary |
| DoS | Malformed script text crashes sidecar | Retryable `ProviderError` classification (providers/base.py) | Crash → job retry loop | Cap sidecar input length; restart policy |

### 9. External providers (OpenRouter, Pexels)

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| Spoofing/DoS | Provider outage stalls jobs | `ProviderError(retryable=...)`; runner retries only retryable (ARCHITECTURE.md); offline test mode | Provider keys' secrecy depends on env handling; not visible here | Vault provider keys; per-provider circuit breaker |
| Tampering | Provider returns malicious URL/content | Provenance (source, license, URL, author) recorded in timeline (P0_LICENSE_AUDIT.md) | Content not scanned before decode | SSRF allowlist (#3); AV-scan downloads |
| Data exfil | Job topic sent to third parties | Inherent to the design (LLM + stock media) | Privacy notice needed | Tenant opt-out / self-hosted-only mode |

### 10. Uploaded source videos (`upload_api.py`, `ingest.py`, `caption_pipeline.py`) — added 2026-10-24

Uploads are the first place customer-supplied media enters the system. Every uploaded byte is untrusted until
`POST /v1/uploads/{id}/complete` accepts it, and it stays untrusted input to ffmpeg afterwards.

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| DoS (disk) | Huge or endless uploads fill the data volume | Declared size checked against the plan cap before any byte is accepted (`quotas.check_upload`, 413); a chunk past the declared size is refused; chunks ≤ 4 MiB; ≤ 5 unfinished uploads per tenant (429); per-plan cap on total bytes of unfinished + ready uploads (`quotas.check_upload_storage`, 413); unfinished uploads older than 24 h are deleted (`ingest.expire_uploads`, on each create and by the worker's sweep) | Up to the plan's upload storage per tenant for a day | — |
| DoS (CPU) | A crafted file makes ffprobe/ffmpeg spin | ffprobe runs with the renderer's RLIMIT_CPU (Linux), a 30 s timeout, `-probesize 50M -analyzeduration 20M`; duration (plan cap), dimensions (≤ 4096 px) and codec allowlist are checked before any decode; every later ffmpeg call is CPU-capped and time-boxed (`render._limits`, `render_timeout_s`) | A valid but expensive stream (e.g. 4K AV1) still costs real CPU up to the job timeout | Run decode in a separate, network-less container (top-10 #4) |
| Tampering / SSRF | A playlist (HLS/m3u8, concat list, `ffconcat`) disguised as `.mp4` makes ffmpeg fetch URLs or read local files | Magic-byte sniff first (ISO BMFF `ftyp` or Matroska EBML only); ffprobe and every ffmpeg read of the source use `-protocol_whitelist file`; the worker forces the demuxer (`-f mov` / `-f matroska`) found at upload time; the container family must match the sniffed bytes. Tests: `test_ffprobe_refuses_network_protocols`, `test_non_video_is_rejected_and_deleted` | ffmpeg demuxer/decoder CVEs on well-formed containers | Keep ffmpeg patched; sandbox (top-10 #4) |
| Elevation (path traversal) | A file name like `../../etc/passwd.mp4` or with NULs | The file name is display metadata only (`ingest.clean_filename`): last path component, control characters removed, ≤ 200 chars. Paths on disk and S3 keys are built from UUIDs only (`ingest.source_path`, `objectstore.upload_key`) | None known | — |
| Info disclosure / tampering | Tenant B reads, appends to, completes, deletes or captions tenant A's upload | Every upload query filters `Upload.tenant_id` (`upload_api._owned`, `api._upload_job`); the worker re-checks the upload's tenant against the job's (`jobs._run_upload_job`). Test: `test_uploads_are_tenant_isolated` | None known | — |
| Repudiation | Disputed uploads | `audit("upload.created" / "upload.ready" / "upload.rejected" / "upload.deleted")`; sha256 of the accepted file stored on the upload and in the job timeline | Audit sink not append-only (top-10 #9) | — |
| Info disclosure (retention) | Source videos kept after the user is done | `DELETE /v1/uploads/{id}`; purging a captioning job also deletes its source unless another unfinished job needs it ; ready uploads with no queued or running job are deleted 7 days after their check (`quotas.READY_UPLOAD_TTL`) | Source kept up to 7 days after upload | — |
| DoS (rate) | Chunk floods | Chunks have their own per-key bucket (`ratelimit.LIMITS["upload"]`: 300 burst, 10/s) so large files do not drain the write bucket | Bandwidth is not metered per tenant | Bytes-per-hour cap |

### 11. Research guardrails (`research/`: PubMed, ClinicalTrials.gov, openFDA, OpenRouter agents)

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| Tampering / harm | A model writes a dose, protocol, injection instruction, cure claim or wrong approval status into a health video | Script may cite only fact-sheet claims; verifier agent at temperature 0; deterministic rules on the final text (doses, protocols, injection verbs, cure/guarantee, treatment advice, unsourced numbers, unlabelled animal evidence, regulatory sentence); FDA status computed from openFDA by code; failure after one rewrite fails the job | Rules are English regexes; a paraphrase they do not know and the verifier misses can ship; a source abstract that is itself wrong is repeated faithfully | Human review queue for medical videos; extend rule lists from production rejects |
| Prompt injection | Topic text or a fetched abstract tells an agent to ignore its rules | Topic and abstracts go in user messages, never system prompts; deterministic rules run after every model step and cannot be talked out of | Injected text could still bias which claims are chosen | Strip instruction-like text from abstracts |
| SSRF | Query text reaches the HTTP layer | Only fixed hosts (eutils.ncbi.nlm.nih.gov, clinicaltrials.gov, api.fda.gov, openrouter.ai) are requested; names are reduced to ASCII word characters before they enter a query | None known | — |
| DoS / cost | Slow or looping model calls | Per-job caps: `VS_RESEARCH_MAX_USD_PER_JOB` (default $0.50) and `VS_RESEARCH_MAX_SECONDS` (600 s); per-host rate limits; disk cache with TTL | Cap is checked before each call, so one call can overshoot it | — |
| Information disclosure | Cache shared between tenants | `research-cache/` holds only public API responses, keyed by a hash of the query; it is never served by the API | A tenant's topic words appear inside cached query URLs on disk | Per-tenant cache prefix if topics become sensitive |

### 12. Reverse proxy, CORS, and route-auth trust boundaries — added 2026-12-12

In production, host Nginx (`deploy/server/nginx-video-studio.conf`) terminates TLS and fronts both the Next.js
dashboard (`127.0.0.1:3100`) and the FastAPI API (`127.0.0.1:8080`) on a single origin, while the Next.js server
calls the API directly over the internal Docker `default` network (`VS_API_URL=http://api:8080`, `web/lib/api.ts`).

| Threat | Scenario | Existing control | Residual risk | Follow-up |
|---|---|---|---|---|
| Cross-origin data exfiltration / CSRF | Third-party website makes credentialed browser requests to `/v1/*` | FastAPI intentionally installs **no `CORSMiddleware`** (no `Access-Control-Allow-Origin` headers, never `*`). Browser requests hit same-origin Next.js Route Handlers (`web/app/api/**`) and `web/proxy.ts`, which read the `HttpOnly` `vs_key` cookie server-side and forward `Authorization: Bearer <key>` to `http://api:8080`. Media downloads (`/v1/media/{token}`, `/v1/studio/shared/{slug}/media/{token}`) also stay same-origin behind Nginx (`media-src 'self' blob:` in `web/next.config.ts`). | None while dashboard and API share an origin; splitting the UI onto a separate origin without an explicit allowlist + CSRF design would break this assumption | If a cross-origin browser client is ever added, require an explicit origin allowlist (never `*` with credentials) and a CSRF review before enabling `CORSMiddleware` |
| Proxy header spoofing (`X-Forwarded-For` / `X-Forwarded-Proto`) | A container on the shared Docker network (e.g. `video-studio-monitoring` or `default`) sends forged `X-Forwarded-*` headers directly to `api:8080` | Host Nginx overwrites `X-Forwarded-For` with `$remote_addr` (`deploy/server/nginx-video-studio.conf`), discarding client-supplied values, and binds both `api` and `web` ports to host `127.0.0.1`. `deploy/server/compose.prod.yaml` restricts Uvicorn `--forwarded-allow-ips` via `${VS_FORWARDED_ALLOW_IPS:-127.0.0.1}` instead of `*`. Direct-loopback preview routes (`/fish-agent/preview*`) reject any request containing `X-Forwarded-For`, `X-Real-IP`, or `Forwarded` (`fish_agent_api._is_direct_loopback`). | Because host Nginx reaches the `api` container across Docker's bridge, Uvicorn sees the Docker bridge gateway IP rather than `127.0.0.1`; leaving `VS_FORWARDED_ALLOW_IPS` at `127.0.0.1` fails closed (Uvicorn ignores `X-Forwarded-*` and logs the bridge IP) until the host's exact gateway IP is configured | On production deploy, inspect `video-studio_default` gateway IP and set `VS_FORWARDED_ALLOW_IPS=127.0.0.1,<gateway-ip>` in `/opt/video-studio/.env` (avoid widening to `172.16.0.0/12`, which overlaps `video-studio-monitoring`) |
| `Host` header injection / DNS rebinding | Attacker sends a forged `Host` header to poison generated links or reach the app via bare IP | Host Nginx's default server block (`deploy/server/nginx/vs-default-server.conf`) drops bare-IP and unknown `Host` requests (`return 444` / `ssl_reject_handshake on`) before `nginx-video-studio.conf`. API-generated links (signed media URLs, `llms.txt`, Stripe redirects, direct-upload URLs) use `VS_PUBLIC_BASE_URL` rather than the incoming `Host` header. | FastAPI does not install `TrustedHostMiddleware`; deployments that expose Uvicorn without a `Host`-filtering reverse proxy lack application-layer host validation | Keep Uvicorn bound to `127.0.0.1` behind Nginx; add `TrustedHostMiddleware` only if a deployment exposes the API without Nginx `server_name` enforcement |
| Accidental unauthenticated `/v1/*` route | A new PR adds an API route and forgets `TenantId` (`current_tenant`) or webhook signature checks | `tests/test_route_auth_coverage.py` inspects the live FastAPI `app.routes` dependency graph (including all included `APIRouter`s and GraphQL routes) and fails CI unless every route depends on `current_tenant`, uses `/metrics` bearer auth, or appears in the reviewed allowlist (`public_probe`, `signed_token`, `webhook_hmac`, `loopback_preview`). It also asserts every `webhook_hmac` route rejects missing and forged signatures when secrets are configured. | Does not verify per-object tenant ownership inside handlers (covered separately by `tests/test_security.py` and per-feature isolation tests) | Keep `tests/test_route_auth_coverage.py` in the required local gate; review every allowlist addition as a security change |

## Top 10 prioritized follow-ups

1. **Per-key rate limiting** on `/v1/*` (auth failures, job creation, batch creation) — `api.py`.
2. **Redis AUTH/TLS** and broker ACL so only API/worker can enqueue (`compose.yaml`, `worker.py`).
3. **SSRF egress allowlist** for all provider URL fetches (deny link-local, private ranges).
4. **ffmpeg resource limits**: CPU/mem caps, stage timeout, input size caps, no-network sandbox.
5. **Prompt-injection hardening**: topic/script content policy filter + system-prompt isolation.
6. **Token hardening**: shorter default signed-URL TTLs, per-job revocation.
7. **Signed timeline**: HMAC over `timeline.json` verified before render (integrity of the render contract).
8. **Least-privilege DB roles** + statement timeouts for API vs. metrics paths.
9. **Append-only audit sink** with retention policy for `observability.audit` events.
10. **Dashboard threat pass** before Next.js ships (sessions, CSRF, CSP, error-page leakage).

### END ===

## Status updates

- 2026-10-21: Redis now requires a password (`VS_REDIS_PASSWORD`, compose fails without it).
- 2026-10-21: ffmpeg runs with a thread cap and an RLIMIT_CPU cap; the worker container has `mem_limit` (default 4g) and `pids_limit: 512`. RLIMIT_AS was tried and rejected: ffmpeg's virtual reservations exceed 8 GB with ~20 inputs.
- 2026-10-21: per-API-key token-bucket rate limits (write 30 burst / 0.5 per s, read 240 / 4 per s) via an atomic Redis Lua script; fails open if Redis is down.
- 2026-12-12: added automated FastAPI route-auth coverage gate (`tests/test_route_auth_coverage.py`) with explicit allowlist and webhook signature assertions, tightened Uvicorn `--forwarded-allow-ips` in `deploy/server/compose.prod.yaml` from `*` to `${VS_FORWARDED_ALLOW_IPS:-127.0.0.1}`, and documented same-origin Next.js proxy CORS and reverse-proxy header trust boundaries.
