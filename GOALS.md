# AIVIDIO (video-studio) — Goals (north-star cascade)

> North star: AIVIDIO turns an original brief into a coherent, technically valid, editable and human-approved video
> through its own production workflow, and is the state-of-the-art video API, CLI and MCP for AI agents.
> Source: docs/agent/AIVIDIO_NATIVE_PRODUCTION_PROMPT.md (@7673d62), docs/product/AIVIDIO_CONTENT_ENGINE.md, owner
> rulings 2026-12-12 · _Last updated: 2026-12-12 · Plan version: v1_
>
> No VISION.md exists yet. These anchors are taken from the execution prompt; run the `vision` skill to make them durable.

## Alignment anchors (every goal must serve these)

**Pillars**
- **P-NATIVE — Own the production engine.** Native deterministic animation, a canonical timeline, provenance, rights,
  hashes; external models are swappable providers, never the authority for state, cost or approval.
- **P-AGENT — The best video API/CLI/MCP for agents.** Every capability reachable by API, CLI and MCP with structured
  output, stable errors, idempotency and live progress.
- **P-SAFE — Production-grade and cost-bounded.** Tenant isolation, secure-by-default, bounded spend across retries and
  workers, no unapproved paid calls or publishing.
- **P-VERIFIED — Verified progress.** Nothing is Done without the full local gate green on the exact commit and evidence
  in plan.json; playable MP4s are measured, not assumed.

**Non-goals (out of scope now):** new integrations or sales channels (Whop parked by owner: "finish the software
first"); new renderers before native animation is complete; frontend work beyond what a backend feature needs; training
models; copying third-party formats, scripts or assets.

**MVP boundary:** the owner's final milestone — three original, human-reviewed videos (native character animation,
narrated landscape explainer, commercial package) from one infrastructure, plus all 122 plan.json tasks closed with
evidence. Everything else is later.

## Goals

### Goal 1 — Everything already built is on main, gate-green  ·  serves: P-VERIFIED
**Done when:** every branch in the loop merge queue is merged (or explicitly parked) with `local-gate` = success on its
exact head; main has one Alembic head; the gate finishes in under 15 minutes.
**Status:** in-progress (2 of 17 merged: #374, #375)
**Sub-goals:**
- [ ] **1a** `rechain-branch-alembic-migrations` — _advances:_ removes the 4-way head collision that would break merges
  of signup/budget/sculta/localize — _accept:_ single-head test passes after each merge
- [ ] **1b** `fix-flaky-cli-desktop-timeouts` — _advances:_ stops load-induced red gates — _accept:_ test passes 20/20
  under load
- [ ] **1c** `shard-and-parallelize-local-gate` — _advances:_ 80 min → <15 min per gate, unblocks the queue — _accept:_
  sharded run equals the serial run (same pass/fail set), wall time measured
- [ ] **1d** `reconcile-plan-json-ids-and-in-review-backlog` — _advances:_ no task-id collisions; In Review cleared —
  _accept:_ id-uniqueness test; 14 ready tasks closed with evidence
**Loop:** each cycle → harvest gates, merge the oldest green branch, re-gate the next; stop when the queue is empty.

### Goal 2 — Safe to put in front of paying users  ·  serves: P-SAFE
**Done when:** 0 critical/high Dependabot alerts; every /v1 route proven authenticated and tenant-scoped by a test;
spend caps hold under concurrency and retries; write routes are idempotent.
**Status:** todo
**Sub-goals:**
- [ ] **2a** `remove-legacy-filmfusion-v0-cves` (194 of 235 alerts, 16 of 17 critical)
- [ ] **2b** `remediate-active-dependency-cves` (remaining 41)
- [ ] **2c** `harden-fish-agent-webhook-auth` (fail-open webhook)
- [ ] **2d** `enforce-route-auth-coverage-test` (209 routes)
- [ ] **2e** `harden-budget-settlement-and-provider-idempotency` (after feat/p0-budget-recovery merges)
- [ ] **2f** `unify-idempotency-keys-on-write-routes`
- [ ] **2g** `replace-thread-unsafe-preexec-fn`
- [ ] **2h** `unify-cost-controls-and-per-tenant-compute-quotas`
**Loop:** each cycle → take the highest-severity open item, ship one fix with a negative test, re-run the alert count;
stop at 0 critical/high and all sub-goals done.

### Goal 3 — One original native episode, end to end  ·  serves: P-NATIVE
**Done when:** the owner's P0 slice is met — one original 60–120 s character episode with stable identity, measured
timing and human review, through one animation stack.
**Status:** in-progress (VS-14-005 built; VS-14-002/003 await owner verdict)
**Sub-goals:**
- [ ] **3a** VS-14-005 merged (feat/vs14-005-voice-timing)
- [ ] **3b** VS-14-006 render, mix, assemble, QA — blocked on VS-14-003 verdict
- [ ] **3c** VS-14-007 `anim make` runner + human gates
- [ ] **3d** `retire-duplicate-animation-stack` (one of anim/ vs animation/)
- [ ] **3e** `converge-held-tools-and-motion-branches` (rework onto the one stack or park)

### Goal 4 — Agents can do everything through API, CLI and MCP  ·  serves: P-AGENT
**Done when:** CLI covers every route (catalog test), docs and llms.txt match the merged API, render-spec covers the
production cases agents need, and untested modules have tests.
**Status:** in-progress (integration branch gating)
**Sub-goals:**
- [ ] **4a** `sync-api-error-envelope-and-llms-docs`
- [ ] **4b** `backfill-untested-api-and-cli-modules`
- [ ] **4c** `extend-render-spec-v2-templates-and-inline-providers`
- [ ] **4d** `add-ingest-serve-and-tenant-destinations`
- [ ] **4e** `neutralize-descript-adapter-branding-and-gate-mvp-spend`

### Goal 5 — Runs reliably in production at studio.aividio.com  ·  serves: P-SAFE, P-VERIFIED
**Done when:** queues are isolated with a dead-letter queue, budget/queue alerts fire, renders parallelize, and the
cutover runbook is dry-run-verified (the live cutover itself needs owner approval).
**Status:** todo
**Sub-goals:**
- [ ] **5a** `separate-celery-queues-and-dlq`
- [ ] **5b** `add-budget-queue-and-worker-observability-alerts`
- [ ] **5c** `parallel-chunk-chromium-render`
- [ ] **5d** `complete-studio-aividio-cutover-readiness`
- [ ] **5e** `decouple-binary-font-assets-from-git`, `clean-stale-domain-worktree-and-rhubarb-docs`

## Sequencing
- **Now:** Goal 1 (it unblocks every other merge; 1a and 1b first) and Goal 2a–2d (small, high-severity security).
- **Next:** Goal 3 (P0 native episode, as soon as the owner's VS-14-003 verdict lands) and Goal 4.
- **Later:** Goal 5, then `split-monolithic-api-cli-mcp-god-files` and `build-code-first-composition-sdk`.

## Drift watch
- **Whop sales channel** (feat/whop-channel) — beyond MVP; parked by owner until the software is finished.
- **Motion engines and media tools** (feat/motion-*, feat/tools-*) — new engines before native animation is complete;
  held until Goal 3d/3e decides rework or park.
- **`build-code-first-composition-sdk`** (our own Remotion) — strategic for P-AGENT but beyond the MVP boundary.
- **Future-software kits** (`extract-agent-cli-style-kit`, `extract-agent-lane-orchestration-kit`,
  `extract-local-gate-runner-package`, `extract-provider-budget-ledger-package`) — serve other projects, not an AIVIDIO
  pillar; do after the MVP.

## Runnable prompts

```text
/goal Goal 1: Everything already built is on main, gate-green
Serves vision pillar: P-VERIFIED. Done when: merge queue empty, one Alembic head, gate <15 min.
Non-goals: new features. Read GOALS.md and .claude/improvement-plans/{rechain-branch-alembic-migrations,
fix-flaky-cli-desktop-timeouts,shard-and-parallelize-local-gate,reconcile-plan-json-ids-and-in-review-backlog}.json first.
Acceptance checks: local-gate success on each merged head; alembic heads == 1; measured gate wall time.
```

```text
/loop Goal 2 — secure and cost-bounded
Each cycle: re-read GOALS.md, pick the open Goal 2 sub-goal with the highest severity, follow its
.claude/improvement-plans/<id>.json, ship one validated change with a negative test, re-count Dependabot alerts.
Stop when: 0 critical/high alerts and all Goal 2 sub-goals checked. Don't repeat completed work.
```

```text
/sub-goal 3b: VS-14-006 render, mix, assemble, QA
Parent goal: Goal 3. Advances it by: produces the first full native episode MP4.
Acceptance criteria: plan.json VS-14-006 acceptance. Dependencies: VS-14-003 owner verdict, VS-14-005 merged.
Smallest correct production-grade change; validate with the full gate; report the MP4 measurements.
```

## Changelog
- 2026-12-12 v1 — first cascade from the comprehensive audit (32 plans in .claude/improvement-plans/) and the owner's
  execution prompt.
