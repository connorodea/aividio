# Conversational FilmFusion agent: implementation design

Status: being built in slices (plan.json VS-13-001 to VS-13-006). Slices 1 and 2 (agent core; remaining tools, grants and audit log) are in the code and off by default; see docs/AGENT.md for what exists today. Schedules are in the API and the worker (VS-13-004); the dashboard chat is in (VS-13-003). The cost view, traces and reconciliation are in (VS-13-006). Continuous mode and owner alerts are in too (VS-13-005); alerts show in the dashboard and API, with no email. Schedules on the dashboard and the cost view are not built yet. Dispatch runs on a worker thread, not a Celery beat process: beat messages would wait behind renders for a worker slot, and the server has little memory to spare. See docs/AGENT.md#schedules.

## Goal

Let a tenant converse with an agent that can operate FilmFusion, and schedule recurring or continuous work. Use Claude Haiku 5.5 by default, with a configurable model. Do not silently escalate to a more expensive model.

## Architecture

- The dashboard provides chat, run history, schedules, pause/resume controls, and a cost view.
- A server-side agent service stores conversations and run state per tenant. It uses the official Anthropic SDK for messages and tool use. The `ant` CLI can provision and inspect Anthropic resources; it is not a substitute for application authorization.
- Expose explicit, typed FilmFusion actions to the agent. Each action uses the same tenant authorization, validation, research checks, quotas, and idempotency as the corresponding API. Never give the model a bearer key, arbitrary shell access, or an unrestricted HTTP client.
- Cover creation, scripts, uploads, drafts, editing, exports, job status, cancellation, assets, analytics, and supported publishing workflows. Report unsupported actions accurately. External publishing and destructive actions need an explicit action grant; a schedule records its allowed actions and limits when created.
- Persist schedules and runs in PostgreSQL. Dispatch due work to Celery with an atomic claim, an occurrence idempotency key, a lease, and recovery after worker loss. Store time zone and next occurrence; make missed-run policy explicit. Continuous mode uses bounded runs with delay and backoff, never a hot polling loop. Users can pause and cancel it.
- Treat document and tool content as untrusted data, not instructions or authority. Record each action, result, failure, and cost without logging credentials.

## Cost control

- Keep Claude usage and downstream generation/publishing costs separate and show both. Retain each provider's existing budget and quota gates.
- Connor selected a $50 per month Claude API budget for now. Make it configurable and keep paid autonomous runs disabled until a budget is configured. Reserve a conservative maximum charge atomically before each model call; account for concurrent workers and settle against the returned token usage. Do not release uncertain charges until reconciled. Stop before another call when the remaining budget cannot cover the reservation.
- Put limits on calls, output tokens, elapsed time, retries, and spend per run. Pause schedules on a depleted budget, missing pricing, uncertain usage, or repeated failures. Alert the owner and preserve the reason. Avoid promising an exact invoice cap unless provider-side spend controls cover delayed or unreported charges.
- Cache stable prompt prefixes where supported. Use batch pricing only for non-interactive work when its delay and execution model fit. Store model, token categories, price version, estimate and provider usage IDs for later reconciliation.
- As checked on 2026-10-31, Claude Haiku 5.5 lists $0.10 per million input tokens and $0.50 per million output tokens for prompts up to 100,000 tokens ($0.125 for 5-minute cache writes, $0.01 for cache hits); longer prompts cost $0.50, $2.50, $0.625 and $0.05. See https://platform.claude.com/docs/en/models/haiku-5-5/overview and https://platform.claude.com/docs/en/about-claude/pricing. Pricing is configuration, not a permanent constant.

## Acceptance evidence

1. Chat can create and inspect a real job through the tenant-scoped API, including its existing medical research and media cost checks.
2. A different tenant cannot read or control the first tenant's conversations, schedules, runs, jobs, or usage.
3. A scheduled run executes once per occurrence across competing workers and recovers after restart; pause and cancellation prevent future dispatch.
4. Concurrent runs cannot reserve above the configured budget. Unknown or delayed billing fails closed. Cost reports distinguish estimates from reconciled charges and include downstream provider costs.
5. Tests cover model failures, invalid tool calls, tool permissions, prompt injection, retries, budget exhaustion, scheduler recovery, and duplicate delivery. A real integration test demonstrates a conversation and an actual playable video with audio, captions, duration, and 9:16 resolution.

## Current setup blockers

None for development: the Anthropic SDK is a dependency and the tests run it against a scripted transport. A live call needs a valid `VS_ANTHROPIC_API_KEY` and `VS_AGENT_ENABLED=true`, which are the operator's step. No live call has been made yet, so acceptance item 5's real integration test is still open, as is comparing the ledger with a real Anthropic invoice (item 4). Job provider costs are recorded per job as far as docs/AGENT.md#costs-and-traces says; the script model call is the main gap.
