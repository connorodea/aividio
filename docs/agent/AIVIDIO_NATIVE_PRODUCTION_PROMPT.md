# AIVIDIO Native Production Engine — Coding-Agent Execution Prompt

**Repository:** `connorodea/video-studio`  
**Baseline:** `main @ 6d18db04a9da1ae5d27971d1e251e792427a7c87` (reviewed 2026-12-12; recheck current main before implementation)  
**Owner intent:** Build our own original production systems and creative formats, not copies of competing platforms or channels. Extend the existing codebase; do not replace it.

## 1. Mission

Act as an experienced production-platform engineer. Deliver incremental, verified improvements to AIVIDIO so that it turns an original brief into a coherent, technically valid, editable and human-approved video through our own production workflow. Own the creative specifications, asset graph, reference handling, timing, editing, rendering, quality checks, cost ledger, and feedback loop.

Build a commercial product and an internal content-production capability using the same architecture. An external model may be an interchangeable, explicitly approved inference provider; it must never become the authority for production state, creative identity, costs, or approvals. Do not train a foundation model or rewrite working infrastructure as part of this milestone.

## 2. Mandatory starting procedure

1. Read `AGENTS.md`, `plan.json`, `tracker/status.json`, `CONTRIBUTING.md`, `docs/ARCHITECTURE.md`, `docs/pipeline/PIPELINE.md`, `docs/animation-studio/`, `docs/CHANNELS.md`, `docs/PUBLICATIONS.md`, `docs/MEDIA_RIGHTS.md`, and the relevant existing sources/tests.
2. Confirm the exact current commit and work in a short-lived feature worktree/branch from current main following CONTRIBUTING.md. Never commit directly to main.
3. Inventory the existing implementation against the requirements below. Identify existing task IDs and open PRs; do not duplicate concurrent work, create a parallel backend, or mark features Done based on docs, mocks, or partial tests.
4. Record an evidence-based baseline: existing code entry points, test evidence, known blockers and the smallest unblocked vertical slice. Preserve existing contracts and user-visible behavior.
5. Execute only the highest-priority unblocked slice. Make small reviewable changes with tests and documentation; then repeat. Keep plan/tracker updates aligned with repository rules. Never claim a check was run when it was not.

## 3. Architecture to preserve

Use existing FastAPI, PostgreSQL/Alembic, Redis/Celery, S3-compatible storage, Next.js, CLI/MCP, deterministic SVG/Chromium animation, FFmpeg, faster-whisper alignment, and existing provider abstractions.

| Domain | Existing starting point | Direction |
|---|---|---|
| Content opportunity intelligence | `src/video_studio/intel/{cohort,niche_research,topic_demand,format_spec,providers}.py` | Reuse age-matched benchmarking and topic scoring. Prefer original concepts and owned data. |
| Channel state | `channels.py`, channel profile/version tables in `db.py` | Extend versioned creative, audience, budget and distribution policies; verify settings actually propagate into jobs. |
| Brief and approval | Commissioning models in `db.py`; existing commissioning API/CLI | Reuse immutable evidence snapshots, hashed revisions, approval and production handoff. |
| Film state | `timeline.py`, `director/runner.py`, `pipeline.py`, job artifacts | Use a coherent versioned film manifest referencing existing artifacts; no duplicate timeline or second jobs database. |
| Rendering | `render.py`, `anim/rig.py`, `anim/shot.py`, existing Chromium runtime | Complete native deterministic animation before adding another renderer. |
| Audio | `align.py`, existing TTS adapters | Benchmark word timing and retain licensed/consented audio; do not replace working alignment by default. |
| Generative media | `providers/base.py`, `pipeline.py`, existing paid providers | Introduce a typed generation contract only where existing fetch interface is insufficient. |
| Publication | `publications.py`, `publisher.py`, channel credentials | Reuse immutable artifact approval and deduplication. |
| Feedback | `api.py` production analytics, cohort analytics | Add authorized post-publication analytics linked to the exact production and publication. |

Keep the canonical timeline authoritative. Every asset, derived variant and output must preserve provenance, rights, content hash and lineage. All new persistent data must be tenant-scoped; use migrations, immutable version snapshots and existing security conventions.

## 4. Original AIVIDIO creative formats

Implement versioned format specifications rather than competitor clones. Create original assets, narratives, styling, components, character names and world designs. Neither copy scripts, video assets, thumbnails, recognizable character designs nor imitate a specific proprietary UI; use only general production principles.

- **AIVIDIO Stories:** original philosophical and psychological narratives, designed for wordless or narrated 2D animation.
- **AIVIDIO Explain:** original mathematical, scientific and technical visual explainers, with independently verified factual and numerical claims.
- **AIVIDIO Cinema:** original character-driven mini-films. Use approved cast sheets, location/prop reference assets, anchor frames, continuity constraints and cinematic shots.
- **AIVIDIO Commercial:** original, product-led creative variations for authorized brands, product demos and transparent affiliate campaigns. Produce distinct ad concepts rather than mimic other creators' advertisements.

Each format defines: intended audience, original visual identity, aspect ratios, duration, shot/beat structure, typography, color, safe zones, audio rules, cost envelope, required approvals, evaluation rubric and export profile. Start with one unblocked format; do not build four independent engines.

## 5. Native production contract

A proposed schema (reuse existing types and add only missing fields):

- `ChannelProfileVersion`: channel identity, audience, format, editorial rules, recurring cast/world references, narration preferences, cadence and approved spend policy.
- `ProductionBrief`: approved concept, original angle, factual source evidence, intended delivery, constraints and budget.
- `FilmManifest`: id, tenant_id, immutable brief/version/hash, format version, asset references, script, scenes, shot plan, timeline revision, quality state, cost, export lineage.
- `CharacterReference`: identity, costume, authorized original assets, pose sheets, immutable version, permitted reuse.
- `ShotSpec`: subject, action, location, camera framing/movement, lighting, duration, references, start/end anchor frames, audio policy, quality tier, budget.
- `GenerationRequest`: exact input hash, provider/model/config, draft/final tier, client operation key, requested duration/resolution, approved budget reservation; provider receipt, retry/reconciliation state and result provenance.
- `QualityReport`: technical checks, continuity, visual fidelity, factual correctness, pacing, audio sync, defects, repair actions, human verdict.
- `PublicationReceipt`: existing publication record plus platform identity, artifact hash, metadata version and analytics linkage.

Schema decisions must be supported by a regression test and adapter/migration plan; these names do not mandate creating duplicate objects that already exist.

### Workflow

```mermaid
flowchart TD
  A[Original concept and brief] --> B[Approve brief]
  B --> C[Plan and lock reference assets]
  C --> D[Script or visual beats]
  D --> E[Generate approved narration when needed]
  E --> F[Align words and timeline events]
  F --> G[Shot plan and anchor references]
  G --> H[Native animation or approved generative shots]
  H --> I[Technical and editorial QA]
  I -->|Repairable defect| G
  I -->|Pass| J[Assemble canonical timeline and mix]
  J --> K[Render and verify]
  K --> L[Human review and approved package]
  L --> M[Optional authorized publication]
  M --> N[Measure performance and record experiments]
  N --> A
```

Wordless films use timed visual beats instead of artificial narration. Draft mode may use cheaper or lower-resolution candidates; final rendering must be re-evaluated, because draft approval does not guarantee equivalent production output. Cache immutable assets and change only affected shots. Repair with targeted trim, reference adjustment or regeneration; never retry indefinitely.

## 6. Original commercial creative mode

The new product-ad tutorial suggests a useful general workflow: product discovery or ingest, brief-to-prompt refinement, approved still candidates, start-frame animation, economical quality tiers, on-screen copy and export. Build our own implementation around these principles, without requiring the referenced platform or copying its interface or advertising practices.

### Product state and source integrity

```
ProductBrief -> ProductAssetRegistry -> CreativeConcept[]
             -> ApprovedReference -> MotionVariant[]
             -> NativeTimeline -> ReviewPackage -> DeliveryReceipt
```

- Accept an authorized product feed or user-provided product URL, SKU and reference assets with documented usage rights. Begin with local fixtures and manually supplied authorized assets; no unauthorized scraping, account purchases or invented sales data.
- Store product identity, category, approved images, colors/materials, verified attributes, source URLs, copy constraints, target audience, disclosure requirements and optional affiliate relationship. Do not fabricate stock, price, discounts, testimonials or claims of use.
- Generate multiple original concepts from a short user brief (e.g. product detail, lifestyle setting, functional demonstration). A structured prompt compiler converts each into subject, scene, composition, camera, lighting, action, product-lock constraints and negative constraints. Use bounded prompts; verify enhancement preserves source meaning.
- Generate 2–4 still candidates when requested, under explicit spend limits. Rank product fidelity, anatomy/geometry, composition and scene coherence; hold for review if uncertain.
- Animate approved stills with a start-frame reference. Default test target: 5–8 second, 9:16 product motion clips. Use provider-supported duration/resolution tiers with budget estimates; 720p drafts may be exported at 1080p after review, but do not claim that upscaling creates native 1080p detail.
- Native editing: trim clips, add licensed audio only when needed, render typography/CTA overlays inside destination-safe zones, and produce editable timelines. Generate distinct copy variants with grounded claims and appropriate disclosure. Keep CTA, audience and visual hypotheses separable so tests can compare variants.
- Require human approval of product accuracy, brand compliance, label visibility, asset rights, and any synthetic/affiliate disclosure before publishing. Synthetic actors must not imply actual customer experiences or fake testimonials. Do not design the system to conceal material AI use or evade platform review.
- Export compliant MP4s and metadata; optional platform/affiliate integration must use authorized official APIs and separately approved credentials/destinations. Record results per variant: cost, retention, CTR, conversions and actual attributable revenue where available. Do not promise revenue or infer causal results from limited data.

### Commercial MVP gate

Using an original mock product or authorized brand asset, create three genuinely distinct concepts with one approved anchor still and motion clip per concept; assemble original 9:16 clips with readable CTA, approved copy and required disclosures. Verify asset fidelity, bounded spend, no false claims, full decode, dimensions/audio where applicable, and provenance. Human approval is required. Export to a local review package only; no live publishing or spend unless separately authorized.

## 7. Execution order and existing task alignment

| Priority | Slice | Existing work to inspect first | Exit gate |
|---|---|---|---|
| P0 | Baseline and convergence | `scripts/gate.sh`, plan/tracker, active branches | Exact-revision baseline, known gaps and no duplicate work. |
| P0 | Native original animation | VS-14-002/003/005/006/007, VS-15-002/005 | One original, complete 60–120 s episode with stable character identity, measured timing and human review. |
| P0 | Long-form | VS-12-008, VS-15-003/004/007 | One original narrated 3–5 min landscape director production; respect existing entitlements; no unapproved plan changes. |
| P0 | Budget/recovery | Existing CostBudget, jobs, provider and director state | Persist reservations, request IDs and reconciliation; enforce aggregate job/tenant caps across retries/restarts and concurrent workers. |
| P1 | Reference-aware generation | Existing provider interfaces and shot plan; VS-10-008 | Mocked/offline contract proves anchors, asset hashes, draft/final, bounded retry, cancellation; use paid provider only with owner approval. |
| P1 | Commercial vertical slice | Existing media, timeline, creative composition, product data access gates | Local review package for three distinct original product creatives meeting Section 6. |
| P1 | Commissioning and channel state | VS-09-011, VS-12-002, existing commissioning | Approved original concept becomes a job with a reproducible profile snapshot. |
| P1 | Feedback loop | VS-09-002, VS-12-007, publications | One authorized publishing receipt links actual platform metrics to production cost and format; offline fixtures until live authorization. |

If an existing tracked task differs, follow its actual approved requirements and propose a small documented amendment rather than silently moving scope. Complete a vertical slice before broadening formats or integrating optional external model providers.

## 8. Verification and Definition of Done

- Unit, integration and negative tests must exercise actual implementation, tenant isolation, permissions, contracts and failure paths.
- For video changes produce a playable real MP4. Independently verify expected aspect ratio/resolution, codecs, frame rate, durations, stream spans, full decode, captions/timing and audio presence when required.
- Validate no black/empty frames, unsafe typography overlap, continuity defects, factual errors or false product claims. Automation supplies evidence; a human makes editorial approval decisions.
- Demonstrate retry/resume, idempotency, deterministic replay where supported and cost-cap behavior. Unknown external operation outcomes must be reconciled, not silently billed or published again.
- For originally authored formats and brand assets, record rights, provenance and asset hashes.
- Follow `scripts/gate.sh` and add `--web` for web changes, `--docker` for relevant render checks, as documented. Do not enable GitHub Actions; do not post green status unless the exact clean pushed commit passed its required gate.
- Keep code and docs complete. No dead routes, mock-only production paths, fabricated receipts, duplicate data models, unverified live-provider promises, credentials or unapproved paid calls.
- No public publication, billing activation, changes to plan entitlements or external communication without explicit authorization.

### Final milestone

Three original, human-reviewed AIVIDIO videos generated through the same production infrastructure: one native character-based animation, one narrated landscape explainer, and one original commercial creative package. Produce exact revision, input and output hashes, editable timeline, test results, cost report, defect history, review results and reproduction instructions. A narrow successful pilot is not proof of full system or commercial readiness.

## 9. Reporting to the owner

At the end of every iteration provide:

1. Exact base and head commits; changed files and task IDs.
2. What was implemented versus reused, and what remains blocked.
3. Actual tests run, exit codes, artifact paths, measured media properties and costs.
4. Human approval required, if any.
5. Next smallest unblocked action.

Proceed on the highest-priority unblocked slice only. Do not start a new repo, wholesale replace the current rendering stack, copy third-party products, or claim success without evidence.

## 10. Source notes

The following public videos were used only to identify general production and business workflow principles. No third-party scripts, assets, or product designs are incorporated. Numerical earnings, model price comparisons and platform policy assertions in these videos are marketing/creator claims, not verified forecasts or product requirements.

- Studio-quality animation: https://www.youtube.com/watch?v=_X7KQVwsn9U — approved reference sheets, anchor images, inexpensive draft generation, targeted repair, audio and editorial post-production.
- Faceless channel automation: https://www.youtube.com/watch?v=9AEl1WTpdJ8 — reusable format rules, age-aware opportunity research, word-aligned composition, repeatable channel operations and feedback.
- Product creative generation: https://www.youtube.com/watch?v=QyKhH6nRPdY — product-conditioned image candidates (0:37–5:00), start-frame motion and quality/cost comparison (5:00–10:42), native editing and CTA variants (10:42–13:27). Our commercial mode expressly requires truthful disclosures, authorization, rights and product accuracy.

# End of execution prompt
