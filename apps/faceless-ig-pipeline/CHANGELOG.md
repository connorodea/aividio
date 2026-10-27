# Changelog

## Unreleased — S13 reproducible offline release gate

- Follow-up release audit eliminated 13 reproducible SQLite fixture resource warnings by explicitly closing test-only read connections and retaining transactional commit behavior. Full 275-test offline suite and eight-command offline smoke remained green; see `docs/verification-s13-hygiene.json`.
- Add a credential-free, network-guarded integration smoke tool covering eight real CLI operations, nine rendered images across the three existing layouts, read-only diagnostics, disabled worker behavior, validated backup/paused restore and empty-account metrics. No production systems contacted.
- Record a fresh complete 275-test offline regression run and source/CLI evidence separately from v0.3.1 and earlier S05–S12 checkpoints. Add a practical go/no-go commissioning checklist; actual Meta access, public media reachability and deployment remain unverified.

## Unreleased — S12 source-grounded takeaway text format

- Add opt-in page-level `creative.formats` (`headline`, `takeaway`), independent of the existing three layouts. The original headline format remains the default. Rotation is deterministic and same-page, and persists in an asset retry checkpoint.
- A configured takeaway requires one short caption-excerpt field from the writer. Local validation checks the 110-character limit, that it occurs verbatim in the caption, claim/source validity and numeric grounding; the independent verifier sees the field. Enabling it invalidates older writing checkpoints, while headline-only checkpoint fingerprints stay compatible.
- The rendered takeaway is visibly labeled **THE PRACTICAL TAKEAWAY**; it does not reword or infer a new public claim. All three layouts retain source labels, illustrative-image marks, and visible ad disclosures; unfit text fails rather than clipping.
- Reports include saved `format_id` in JSON/CSV and page/format insight coverage without guessing legacy formats, comparing outcomes or changing affiliate decisions. No new database schema or live provider work.
- Fourteen new offline regressions bring the full suite to **275 passing tests**, including integration recovery without a second LLM call, renderer bounds/disclosure for all three layouts, formatting defaults, writer/verifier checks and reporting. See `docs/verification-s12.json`. No Instagram publishing or deployment.

## Unreleased — S11 bounded worker backlog processing

- Replace unbounded recovery and publish-queue scans with SQL-filtered, bounded due batches. Persist stable cursors in runtime state, rotating through eligible rows without re-fetching the full queue into Python.
- Limit each tick to six reconciliation work items, six in-window publishing work items **shared** across pre- and post-generation passes, and 100 expired, definitely unsubmitted rows for incremental `missed` cleanup (configurable within validated bounds). Do not process the same stalled post twice within one tick.
- Preserve uncertain-write holds, recovery-before-publish ordering, page/account controls, cooldowns and the final grace-boundary recheck. Explicitly exclude blocked/deferred rows from eligible work; no database version change or queued-state reset.
- Before the fix, offline regression fixtures showed 250 reconciliation calls, 500 publication work-item visits across two passes, and 240 expiry updates in a single tick. Afterward, 261 offline tests pass, including seven new bounded-backlog/config/safety regressions; see `docs/verification-s11.json`. No live Meta requests or deployment.

## Unreleased — S10 observed insight freshness and creative context

- Reports include saved source URL/domain, creative template/background context and per-post insight freshness without inferring a template for legacy rows.
- Distinguish current (24-hour default), stale, never-observed and not-applicable snapshots; per-metric states separately identify unavailable, unrequested, observed zero and observed nonzero values. Page/template coverage summarizes observation completeness, not winners.
- Use only historical insight snapshots matching the post's currently bound media ID. Preserve historical rows and cumulative metrics, existing ratio rules, page/currency boundaries, import attribution and review-only comparison policy. No schema migration.
- Add CSV columns without removing prior fields, retaining formula-safe export. Four new regressions bring the offline suite to 254 passing tests (17 focused), with canonical macOS `TMPDIR=/private/tmp`. See `docs/verification-s10.json`. No live Instagram insights, affiliate outcomes or deployment verified.

## Unreleased — S09 niche-aware discovery shortlisting

- Rank feed titles against the configured page keywords before exhausting the bounded article-fetch window. A relevant older title can survive large volumes of newer unrelated entries. Date, HTTPS, domain and source-validation gates remain in place.
- Reserve a small, deterministic sample across the age range for stories with generic titles but niche-relevant article bodies. Use the existing planner to rank confirmed content; missing evidence and unrelated articles remain ineligible. Sampling is heuristic, not exhaustive.
- Incorporate the page's niche, topic tags and editorial configuration into discovery-cache identity. Default callers without page context retain the previous newest-first behavior. No database migration.
- Five new deterministic mock-feed regressions; 250 offline suite tests and 42 focused tests passed. See `docs/verification-s09.json`. No live source providers or Meta service validated.

## Unreleased — S08 relevance-first affiliate offer rotation

- Rotate among the strongest matching approved, enabled and unexpired offers using a bounded 30-post same-page history. Least usage wins; then least recent use and stable offer ID. Stronger tag overlap continues to take priority, independent of sales or guessed conversion data.
- The history includes prepared and uncertain queued promotions, excludes known missed/blocked and future slots, and does not cross page boundaries. Existing post snapshots, cadence, disclosures, program restrictions and publication-time checks remain unchanged. No schema migration.
- Seven isolated rotation regressions and one end-to-end mocked generation integration case added; 245 offline automated tests passed. See `docs/verification-s08.json`. No live affiliate program, audience or conversion performance verified.

## Unreleased — S07 read-only public media commissioning

- Added explicit `probe-media POST_ID` CLI command for one existing generated JPEG. Reads only existing SQLite state and local image; compares SHA-256 with an HTTPS GET response, validates RGB JPEG decoding, 1080 × 1350 dimensions, MIME, HTTP 200 and bounded bytes/time. Returns nonzero on any failed check.
- Require a global-only DNS result and pin the validated IP for the connection while preserving TLS hostname verification; refuse redirects, unsafe/malformed origins, local symlinks and unexpected file paths. No Meta token, generation, mutation or publication.
- Ten offline regression tests cover success and read-only access, IP pinning, unsafe/mixed DNS, redirects, HTML, corrupt and incorrectly sized JPEGs, byte differences, missing/disabled state, transfer limits, time deadlines and CLI behavior. Full offline suite verification is in `docs/verification-s07.json`.
- This probe establishes only reachability from its execution host at the time tested, **not** reachability from Meta or authorization to publish.


## Unreleased — S06 bounded public listings

- Query only published rows from enabled page IDs with a parameterized SQLite limit of 30 and deterministic slot/ID ordering; avoid loading the full historical queue into Python.
- Filter malformed and non-object draft JSON before applying LIMIT, so unsuitable historical payloads cannot crowd out valid cards. Requires SQLite JSON functions; no schema migration.
- Three regression tests exercise 600-row mixed fixtures, public/per-page rendering, bounded hydration, ties, disabled pages and invalid limits. Full offline suite: **227 passing tests**.

## Unreleased — S05 resilient public routes

- Treat optional `sync_tracking` and `record_request` failures as measurement outages, not reasons to return HTTP 500 for a verified published context page, approved source link, eligible affiliate redirect, or queued media.
- Preserve all publication, page, offer-approval/snapshot and HTTPS source allowlist checks before outbound redirects. Log only the failing measurement operation and exception class, never exception messages or request data.
- Three failure-injection regression tests cover optional initialization, write failures, and unbypassed privacy/destination gates. Verified offline suite: **224 passing tests**; no live Instagram or provider requests.
- Reports remain request-counter summaries, not proof that every request was captured during a storage outage. Review sanitized warnings when interpreting recorded zeros.

## 0.3.1 — Initial 12-hour sprint checkpoint

### Fixed

- Validate downloaded and cached photos with bounded full decoding, supported format/MIME matching and a single-frame requirement. New photos use atomic replacement; invalid downloads preserve the previous destination.
- Recover old corrupt photo caches without repeating verified copy or paid model work. Remove only the confirmed-invalid expected managed file before clearing its references, so graphic fallback and backups remain compatible. Changed files, symlinks and cleanup failures hold recovery instead of silently deleting unrelated data.
- Recheck the publication grace deadline after API preparation and after the saved publish intent. Never initiate the public request after the observed deadline; preserve reconciliation of requests already sent or known published. A pause after intent safely retains the unsubmitted container.
- Include saved account binding in `doctor --live` through a read-only existing-database lookup, without creation, migration or binding writes. A different saved account prevents readiness from passing.
- Validate newly created backups with the full restore validator before installing the final ZIP. Missing references, corrupt image pixels and invalid exports now fail backup creation, with no completed output installed. Success includes `restore_validation` and `schema_version`.

### Continuation and verification

- Added a finite engineering backlog, acceptance criteria, persisted cycle log and exact temporary task prompt. The existing daily content-drafting task is unchanged.
- 221 automated tests passed, including 35 added regressions; six targeted CLI checks passed. Independent review reproduced and verified the corrupt-cache-to-fallback-to-backup interaction. Exact current evidence is in `docs/verification.json`; v0.3 release evidence is retained separately.
- No configuration or database schema change. No live provider/Meta calls, public publication, real sales, Docker image build or server deployment occurred.

## 0.3.0 — 2026-10-27

This release preserves completed generation work across downstream failures, adds visual variety and per-post context pages, and makes state restoration reviewable. Publication and scheduled insights remain disabled by default.

### Added

- Written and verified generation checkpoints. A written checkpoint avoids another writer call when verification is retried; a verified checkpoint avoids repeating both paid stages after photo/render failures. Reuse validates policy/model identity, checkpoint/source age, allowed source, local evidence, prior source use and current near-duplicate history.
- Separate `asset_attempts_per_slot` control, default `3`, alongside paid generation-attempt budgets; `checkpoint_max_age_hours` defaults to `24`. Resuming verified assets does not spend another paid generation attempt. Checkpoint stage and asset-attempt counts appear in operational status.
- Reuse of successfully fetched photographs only after matching their expected local path and saved SHA-256. Selected templates persist across asset retries.
- Three deterministic 1080 × 1350 layouts: original `photo-headline`, image/text `split`, and centered `framed`. Per-page allowlists rotate through recent usage with deterministic tie-breaking. Templates alter presentation without changing factual copy; unsupported glyphs, insufficient accent contrast and unfit text are rejected.
- `demo --all-templates [--output PATH]` produces all three sample posts in all three layouts. Old configs retain the original layout; the example opts into all three.
- Per-post `/posts/POST_ID` context pages and `/read/POST_ID` source redirects, with sources, photo credits, disclosures and currently eligible matching offers. Source redirects use only saved allowed-domain HTTPS destinations.
- Aggregate post/source/offer request observations with explicit coverage periods. `funnel_tracking.enabled` defaults to `true`; explicit `false` stops new aggregates and legacy redirect counts while links remain usable. The application stores no IP addresses, cookies, fingerprints, referrers or user-agent values.
- `inspect-backup ARCHIVE` and `restore-backup ARCHIVE --destination PATH`, both usable without configuration or credentials. Inspection validates archive paths, hashes, supported database structure, references and media. Restore installs only into a new/empty target, preserves queue/history/account bindings, rebases known artifact paths and sets the global pause. Configuration and credentials are supplied separately; no automatic resume occurs.

### Improved

- Caption and JSON exports use atomic replacement. Failed exports can be rebuilt from canonical post state without model or publication calls. The worker repairs a bounded recent set; `repair-exports` checks full history and can run alongside it.
- Retained checkpoints can resume due work while its publication grace window remains open. Retry limits and daily counters survive restart; a verifier-only retry still consumes a paid attempt, while verified asset retries use their own limit.
- Unfinished slots reserve their sources to avoid repeated paid work across slots. Expired windows release reservations; exhausted asset checkpoints do not consume the per-tick work allowance or starve other slots.
- Backups exclude crash-leftover partial files and unmanaged filenames so generated archives remain compatible with strict restoration checks.
- Tracking excludes HEAD, obvious crawlers, prefetch/prerender/preview and explicit browser privacy preferences. Reports distinguish current intervals, retained observations and unknown history. No historical zeros, unique-visitor claims or conversion rates are inferred; direct-link offer requests remain unknown.
- Legacy redirect history is preserved separately from the new coverage periods. Commission-per-click yield is unavailable when measurement windows cannot be aligned. Existing commission status, currency and audit-history rules remain in force.

### Upgrade and verification

- Config schema `version` remains `1`; application release is `0.3.0`. Preserve existing data/volume, page IDs, account bindings, queue/media IDs, commissions and history. Do not reset uncertain publications. See the [upgrade procedure](README.md#upgrade-from-v01-or-v02).
- Back up before upgrading. A restored destination starts globally paused and cannot overwrite existing data or a worker lock. Hash validation detects corruption, not archive authorship; retain trusted backups and separately protected configuration.
- See [verification](docs/verification.json) and [migration evidence](docs/upgrade-verification.json) for recorded offline tests and command checks. No live LLM, Pexels or Meta validation, real publication/insights/revenue, Docker image build or server deployment is claimed.
- Checkpoint reuse starts only after a stage is durably saved. Source snapshots are revalidated locally rather than fetched afresh on every retry. Source scoring, duplicate detection and model grounding retain their documented limits.

## 0.2.0 — 2026-10-27

This release improves editorial selection, persists recurring work limits and recovery state, and adds observed performance reporting. Publication and scheduled insights remain disabled in the example configuration until configured by the operator.

### Added

- Deterministic ranking by niche fit, freshness, source preference and variety, with recorded score components and selection reasons.
- Configurable pillars and angle rotation from recent page history. Off-topic articles, repeated sources and similar source titles are filtered; generated headlines receive local near-duplicate checks before image retrieval.
- Atomic persistent daily generation-attempt budgets at global and page scope, with a configurable budget timezone. These limit attempts rather than dollars, tokens or individual model calls.
- Generation preflight, persistent discovery caching, bounded source retries, exponential cooldowns, supported `Retry-After` handling and relevant account-level cooldowns.
- Persistent global/page pause controls, completed-tick heartbeats, operational status and Docker health checks. Heartbeat health does not establish generation/publication success; status reports missing configuration.
- `status`, `pause`, `resume`, `reconcile`, `retry-blocked` and `backup` commands. Reconciliation, retry and backup require a stopped worker and its exclusive lock.
- SQLite/media backup archives with integrity and referenced-media checks and a SHA-256 manifest. Configuration and credentials require separate preservation.
- Opt-in scheduled Instagram insights and explicit `sync-insights`. Snapshots retain history; missing metrics stay unknown, observed zeros remain zeros and cumulative observations are not summed.
- JSON and compact CSV reports with editorial context, descriptive ratios and same-page/same-currency offer comparisons gated for human review.
- Optional commission CSV `network` and `updated_at`, provider-scoped transaction IDs, immutable attribution, ordered corrections and audit history. Five-column v0.1 imports remain supported.

### Improved

- Instagram Login identity reads use `user_id,username`; Facebook Login retains `id,username`. Both normalize to the same verified account representation.
- Persistent page rotation reduces starvation under a small per-tick generation limit.
- Due publication runs before generation and again afterward, refreshing the clock so slow generation cannot bypass the lateness window.
- Missing credentials and empty/off-topic discovery defer before consuming a daily attempt. Failures after reservation remain counted across restarts.
- Definitive retryable publishing failures use persisted cooldowns and can reuse known containers. Ambiguous writes stay held for read-only reconciliation without automatically submitting again.
- Account-binding checks now cover recovery, manual reconciliation and insights. Manual reconciliation verifies remote media, ownership and the full saved caption/reference.
- `retry-blocked` can release a definitive rejection within the publication grace window, including after its scheduled time. Normal checks rerun; uncertain publication cannot be released this way.
- Commission imports are atomic and idempotent. Stale snapshots are ignored; amount corrections and status downgrades require newer timestamps. Reversals are excluded from paid totals and shown separately.
- Reports surface invalid legacy attribution and exclude it from totals. Unmeasured direct-link clicks remain unknown; provider-reported payment is not described as verified bank receipt.

### Upgrade notes

- Config schema `version` remains `1`; application release is `0.2.0`. Merge optional controls into existing settings without replacing page/account configuration or credentials.
- State changes are additive. Preserve the database and media together, including page IDs, account bindings, publication IDs, source history, clicks and commissions. Existing commission IDs retain `legacy`.
- Back up v0.1 with its writers stopped. Keep the existing Compose project name and `state` volume; do not remove the volume to upgrade.
- Pausing does not release the worker lock. Stop the worker before `reconcile`, `retry-blocked` or `backup`.
- Use a new page ID for another Instagram account. Never delete an uncertain post or its account binding to force another publication.
- See the [README upgrade procedure](README.md#upgrade-from-v01-or-v02) and [upgrade verification](docs/upgrade-verification.json).

### Verification and limits

- Offline tests, real CLI smoke invocations and a representative upgrade from the actual v0.1 database schema passed. Details: [verification](docs/verification.json), [upgrade verification](docs/upgrade-verification.json).
- No live LLM, Pexels or Meta operation was validated for this release. No real Instagram publication, insights collection, affiliate sale, Docker image build or server deployment is claimed.
- Ranking and duplicate detection are heuristics; grounding checks can still err. Comparison gates are operational thresholds, not statistical significance, and never trigger strategy changes.
- Scope remains single-image feed posts. Reels, carousels, affiliate enrollment, automatic provider transaction imports and a VideoStudio integration are not included.

## 0.1.0

Initial implementation: official-feed discovery, source-grounded drafting and verification, original image rendering, persistent scheduling, an official Instagram publishing adapter with uncertain-outcome recovery, affiliate eligibility/disclosure, bio/media service, click tracking, commission CSV import and Docker Compose files. Delivered with offline examples and tests; no live publication or server deployment was performed.
