# Faceless Instagram Engine — v0.3.1

A self-hosted automation that turns recent primary-source articles into original Instagram image posts, matches configured affiliate offers, and publishes on a schedule through Meta's official API. Version 0.3 adds reusable writing/verification checkpoints, three creative layouts, per-post context pages and measured request counts, repairable exports, and validated backup restoration. Version 0.3.1 strengthens photo recovery, publication timing, account diagnostics and backup creation.

The starter page is **OPERATOR DAILY**, covering practical AI tools and business workflows. It is a configurable demonstration brand, not a claimed Instagram handle. The creative format follows the supplied example: a photograph, dark gradient, large condensed white headline and lime highlighted phrase. The implementation does not reuse the example account's branding, photograph or statistics.

The canonical source is [connorodea/Faceless-ig-pipeline](https://github.com/connorodea/Faceless-ig-pipeline), branch `main`. Source, examples, verification evidence and sprint progress are checkpointed together in Git commits. Keep local configuration, credentials, runtime data and backup archives outside version control.

## Delivery and verification status

| Component | Status |
|---|---|
| Source ranking, writing and verification | Implemented; offline tests passed; live provider calls require credentials |
| Original 1080 × 1350 image renderer | Three deterministic layouts and opt-in source-grounded takeaway copy; offline creative geometry and visual checks |
| Scheduling, checkpoints, budgets and operator controls | Implemented with SQLite persistence and one-worker process locking |
| Official Instagram publisher and insights adapter | Tested against simulated API responses; no real account connected, posts published or insights fetched |
| Affiliate matching and disclosure | Implemented; no approved offers configured |
| Public media, bio and per-post context pages | Implemented for local use; no public domain deployed |
| Request measurement and commission reporting | Aggregate observed requests and imported transactions; no real audience or sales data |
| Backup inspection and restoration | Validated archive restore to new/empty destinations; restored workers remain paused |
| VPS deployment | Docker Compose files supplied; Docker image build and deployment have not been performed |

Offline test, CLI and migration evidence is recorded in [docs/verification.json](docs/verification.json) and [docs/upgrade-verification.json](docs/upgrade-verification.json). These checks do not establish live end-to-end operation. Complete account-specific commissioning before enabling publication. See [CHANGELOG.md](CHANGELOG.md) for release changes.

A repeatable **offline release smoke gate** runs all nine demo variants, offline diagnostics, a safely disabled worker tick, status, validated backup/restore and empty-data reporting. It isolates temporary data, removes credential variables and verifies a Python socket-blocking guard in child processes. Run `python scripts/verify_offline_release.py` after installing dependencies; see [release readiness](docs/release-readiness.md) and [S13 evidence](docs/verification-s13.json). This is not a live-service or production approval.

### Temporary improvement sprint

The authorized engineering sprint runs from October 26, 2026 at 11:51 PM to October 27 at 11:51 AM in America/Denver. The first checkpoint ships the v0.3.1 reliability fixes. Hourly continuation runs resume the latest `main` commit, select a finite unfinished work package, verify changes and push another checkpoint. This is scheduled execution rather than a continuous process. The existing daily content-drafting task keeps its cadence and scope.

[docs/sprint-state.json](docs/sprint-state.json) contains the finite backlog, acceptance criteria, deadline and active-cycle lease. [docs/sprint-log.jsonl](docs/sprint-log.jsonl) records completed work and exact evidence. Every continuation fetches the current remote branch and respects an unexpired lease. Lease and completion checkpoints use commits and non-force pushes; a rejected push requires fetching and reconciling newer work. No new implementation begins within the final 30 minutes. The final scheduled run closes out the sprint.

## What happens automatically

1. Discover dated articles from configured official RSS/Atom feeds and allowed domains. Cache results to reduce repeated requests.
2. Rank eligible articles for niche fit, freshness, source preference and variety. Skip stale, undated, inaccessible, off-topic and repeated candidates.
3. Choose a relevant content pillar and an underused angle. Reserve an attempt against both global and page daily limits.
4. Generate an original headline, highlighted phrase, caption and evidence record, then save a written checkpoint. Reject near-duplicate headlines before photo retrieval and rendering.
5. Check evidence and numeric context against the retrieved source. A separate model call checks public copy; uncertain output is rejected and approved work becomes a verified checkpoint.
6. Fetch a Pexels image or reuse a successfully cached image after checking its SHA-256 hash and fully decoding its pixels. Preserve photographer, source and license metadata. An original abstract graphic is an explicit optional alternative.
7. Choose an allowed layout, match an eligible affiliate offer and render a 1080 × 1350 RGB JPEG. Keep illustrative/source labels visible, plus ad and caption disclosures when promotional.
8. Persist the complete post. Write caption and JSON exports atomically; repair missing or outdated exports from saved state without regenerating the post.
9. Publish due posts when both switches are enabled, identity checks pass and API quota is available. Resolve uncertain previous outcomes before further publication on that page.
10. Update the bio and per-post context pages. Measure eligible page/source/offer requests within recorded tracking periods. Optionally collect Instagram insights and report imported affiliate transactions separately.

AI checks can still make mistakes. Source support and an independent model pass reduce risk; they do not independently establish truth. The pipeline can leave a slot empty when no suitable content passes its checks.

## Quick offline preview

Python 3.12 or newer is recommended. Pillow supplies rendering; Gunicorn serves the production web application.

```bash
git clone https://github.com/connorodea/Faceless-ig-pipeline.git
cd Faceless-ig-pipeline
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m faceless_ig demo
python -m faceless_ig demo --all-templates --output examples/template-variants
python -m unittest discover -s tests -v
```

The default demo writes three JPEGs, captions and layout records to `examples/rendered/`. `--all-templates` renders the three sample posts in all three styles, producing nine JPEGs with their records in the chosen directory. Neither mode calls AI, fetches photos, creates live queue entries or publishes. `examples/photo-style-reference.png` is an original generated creative demonstrating the photographic treatment, separate from the deterministic offline renderer.

## Configure one page

```bash
cp config.example.json config.json
cp .env.example .env
```

Edit both files. Keep tokens out of source control and chat. The Python CLI reads credentials from the process environment and does not automatically load `.env`; Docker Compose loads it for the worker.

| Setting | Purpose |
|---|---|
| `llm.model` | A model available to your account supporting the adapter's chat-completion JSON mode |
| `OPENAI_API_KEY` | Provider credentials; `LLM_BASE_URL` can select another compatible public HTTPS endpoint |
| `PEXELS_API_KEY` | Stock-photo lookup for photographic posts |
| `IG_ACCOUNT_ID` | Instagram professional account ID, not username |
| `IG_ACCESS_TOKEN` | Token for the configured Meta login route |
| `META_GRAPH_API_VERSION` | A supported version from your Meta app configuration; intentionally not guessed |
| `instagram.expected_username` | Exact username without `@`; checked alongside numeric account ID |
| `instagram.login_method` | `facebook` for the implemented affiliate/paid-partnership route; `instagram` for editorial-only operation |
| `public_base_url` | Public HTTPS origin serving `/media/<post-id>.jpg` for Meta to fetch |
| `PUBLIC_DOMAIN` | The same hostname without `https://`, for optional Caddy hosting |
| Page `slots` / `timezone` | One to four local publishing times; the example uses 11:30 and 17:30 in America/Denver |

The schedule is a starting experiment, not a claim about optimal times. Global `publishing_enabled` and page `auto_publish` are false by default. Draft generation can run after provider credentials are configured. After commissioning identity, hosting, API eligibility and any offers, enable both switches. No per-post approval is required afterward; automated checks continue.

For multiple pages, copy the page object and assign a unique ID, brand, topic, sources, account and credential environment variables. Each page has its own schedule, editorial history, deduplication and daily attempt limit. The worker rotates the first generation opportunity across pages; global budgets still apply. This is a trusted single-owner application, not a multi-tenant SaaS permission system.

Treat page IDs as stable account identities. Once bound, a page cannot be redirected to another Instagram account by editing configuration. Use a new page ID for a new account. Publication, recovery, manual reconciliation and insights check the stored binding where present.

## Editorial controls

| Page `editorial` key | Behavior |
|---|---|
| `keywords` | Explicit niche terms; otherwise use topic tags and meaningful niche words |
| `exclude_keywords` | Reject candidates whose titles contain these terms |
| `preferred_domains` | Add a ranking preference within the allowed source domains |
| `pillars` | Named themes with optional `keywords` and `angles`; relevance comes first, then recent usage |
| `duplicate_threshold` | Local headline-similarity threshold; example: `0.82` |

Each selected article retains `niche_fit`, `freshness`, `source_preference` and `variety` score components, reasons, matched terms, pillar and angle. This deterministic heuristic is not a reach, accuracy or revenue forecast. Source preference cannot make an off-topic or outdated article eligible. An angle guides framing without permitting unsupported claims.

The discovery fetcher first shortlists dated source metadata using the page's editorial keywords. It prioritizes titles matching the niche and reserves a small set of evenly distributed generic-title probes to find possible body-only relevance, under the same bounded article-fetch budget. Excluded titles and off-allowlist URLs are skipped before downloading article bodies. The full article text still has to pass relevance checks, and final copy is independently verified; the shortlisting heuristic does not guarantee every story is found. Discovery caches are scoped by the source configuration and editorial vocabulary, so changing page interests invalidates prior cached shortlists.

The planner checks URLs and similar source titles against recent page history. Generated headline-plus-highlight text also receives a token/sequence similarity check against recent drafts and published posts. It catches exact matches and light rewrites without an embeddings service, preserves changed numbers and negation, and does not guarantee detection of every semantic paraphrase. Database uniqueness checks still protect page/slot, source and exact content hashes.

## Creative templates

Set `creative.templates` inside each page to a nonempty, unique list of allowed layouts. The new example enables all three:

```json
"creative": {
  "templates": ["photo-headline", "split", "framed"],
  "formats": ["headline"]
}
```

| Template ID | Layout |
|---|---|
| `photo-headline` | Original full-image treatment with a dark fade and left-aligned white/lime headline |
| `split` | Separate image panel, left-aligned headline and lime takeaway band |
| `framed` | Centered white/lime typography within a fine border over a darkened image |

Old configurations without this setting keep `photo-headline`. Selection balances the last 30 eligible same-page layouts, favors less recent use when counts tie, and breaks remaining ties deterministically using the post ID. The selected template is saved with the asset checkpoint and resulting layout.

Templates rearrange the same source-grounded copy; they do not create new claims. Every output stays 1080 × 1350 RGB JPEG with auditable text bounds, source attribution, illustrative-image labeling and any ad disclosure. Text that cannot fit is rejected rather than clipped. Unsupported font glyphs and accents with insufficient brightness contrast are rejected. The bundled dark/white/lime palette remains the default.

### Opt-in takeaway text format

**Headline cards remain the default.** To make some cards focus on a source-supported practical takeaway rather than repeating the news headline, set `creative.formats` to `["headline", "takeaway"]`, or use only `["takeaway"]`. The two text formats work with the same three visual templates; no new layout or database migration is required.

The writer produces a short additional `takeaway` sentence (maximum 110 characters), copied **verbatim from the caption** and covered by the source's evidence. When takeaway is enabled the sentence is required, locally checked and independently included in the verifier's review. The selected format rotates fairly within the page's recent history and is persisted with the verified draft's asset checkpoint, so a failed rendering attempt does not invoke the language model again or silently change formats. A takeaway card uses the visible editorial label **THE PRACTICAL TAKEAWAY** and the approved sentence as its large colored body; the caption still carries the original source-grounded headline and full context. Existing pages without `creative.formats` continue creating headline cards without extra writer requirements.

Reports preserve the selected `format_id` in per-post JSON/CSV, with separate page/format insight coverage. Legacy posts with no saved format are reported as unknown, **not guessed**. Format coverage is not a winner, conversion, or causal-performance recommendation. Keep publication disabled until a real account and public image origin are commissioned.

## Attempt limits, caching and retries

Values shipped in `config.example.json`:

| Setting | Example value | Effect |
|---|---:|---|
| Global `daily_generation_attempts` | 12 | Reserved generation attempts across all pages per budget day |
| Page `daily_generation_attempts` | 4 | Reserved attempts for that page per budget day |
| `budget_timezone` | America/Denver | Calendar timezone for both daily counters |
| `generation_attempts_per_slot` | 2 | Maximum paid writing/verification attempts for one slot |
| `asset_attempts_per_slot` | 3 | Separate photo/render attempt limit for the retained verified draft |
| `checkpoint_max_age_hours` | 24 | Maximum age of reusable written/verified work |
| `max_posts_per_tick` | 2 | Generation work considered in one pass |
| `lookahead_hours` | 24 | Draft planning horizon |
| `discovery_cache_minutes` | 15 | Persistent discovery cache lifetime; equivalent source configurations share results |
| `retry_base_seconds` / `retry_max_seconds` | 300 / 21600 | Exponential failure cooldown base and cap |
| `reconcile_interval_minutes` | 15 | Interval between unresolved publication checks |
| `max_publish_lateness_minutes` | 120 | Publication grace window; older queued posts become `missed` |
| `max_recovery_per_tick` | 6 | Maximum uncertain-publication reconciliation attempts per worker pass |
| `max_publish_per_tick` | 6 | Maximum in-window publication work items across both due passes in one tick |
| `max_expired_per_tick` | 100 | Maximum definitely expired, never-submitted posts marked `missed` per tick |
| `heartbeat_stale_seconds` | 1800 | Completed-tick heartbeat age allowed by the health check |

**Daily budgets count paid generation attempts, not dollars, tokens, published posts or individual model calls.** An attempt can include writing and verification, or only verification when a written checkpoint exists. Reservations remain counted after failures. Resuming a verified draft for photo/render work consumes its separate asset limit without reserving another daily generation attempt. SQLite counters survive restarts. The budget day is when paid generation occurs, even for a later slot. Configure provider-side billing controls separately for monetary limits.

Preflight catches missing model/provider/photo configuration before reserving an attempt. No fresh relevant source also defers without consuming a daily attempt. Repeated source failures and terminal quality rejections are bounded; there is no recursive rewriting loop.

Retry deadlines survive restarts. Transient failures use backoff and supported `Retry-After` values, which may exceed the ordinary cap. Definitive publishing rejections can be blocked for repair. An ambiguous publication write enters reconciliation and never automatically authorizes another submission.

**Large recovered queues:** Scheduled recovery and publication now use due-only, page-scoped SQL batches rather than hydrating and traversing the entire queue. Saved ID/slot cursors ensure bounded continuation across worker ticks even when a post remains unresolved, and a post cannot be attempted twice across the pre- and post-generation due passes in one tick. Reconciliation of previously submitted or uncertain outcomes precedes new publishing work. Expired `ready`/`container_ready` posts are marked `missed` in batches, without blocking in-window posts; a large expired backlog may take multiple ticks to clear. Pauses, persistent account binding, offer checks and the last-moment publication grace check remain mandatory. The limits bound application work-item counts, not the wall-clock duration of a slow third-party request. Use `status` and `doctor` to inspect the worker heartbeat; a healthy heartbeat is not proof of publication success.

### Resume completed work and repair exports

A `written` checkpoint keeps the writer's result if verification later fails transiently. Retrying verification still counts as a paid attempt, but does not call the writer again. A `verified` checkpoint keeps both completed stages when a later photo or rendering operation fails. Asset retries can continue after restart within their own limit. A stage becomes reusable only after its checkpoint has been saved; a crash before that boundary can still require repeating it.

Reuse checks the writing-policy/model fingerprint, checkpoint age, original source date and allowed HTTPS domain, local evidence grounding, prior source use and current near-duplicate history. Invalid, expired or policy-mismatched work is discarded. These checks use the saved source snapshot; they do not imply that the live article is fetched again on every retry. A successful photo is reused only when its expected local file and stored SHA-256 match. Current offer eligibility is checked again when constructing the final asset.

Photo downloads and cache reuse also require a fully decodable, single-frame JPEG, PNG or WebP, no larger than 15,000,000 bytes or 40,000,000 pixels. New downloads must match their declared MIME type and are written atomically. A proven-invalid legacy cache is removed only at the expected managed path, with replacement/symlink checks, before its checkpoint references are cleared. Verified copy survives for refetch or configured graphic fallback; cleanup failure holds the attempt. This prevents a discarded corrupt photo from blocking later backup validation.

An unfinished checkpoint reserves its source against other slots for the same page. That reservation ends when the checkpoint expires, its publishing window closes or it becomes invalid. Slots that have exhausted their asset limit are skipped before consuming the per-tick work allowance, so other work can continue. Increase the asset limit explicitly after repairing a persistent asset failure if another attempt is appropriate.

Caption and JSON exports are derivatives of the canonical SQLite post. Each file is written through an atomic replacement. Export failure does not repeat generation or publication. The worker checks a bounded recent set and repairs up to eight changed/error entries from the newest 500 posts per pass. `repair-exports` checks the full history and can run while the worker runs; it only rebuilds derivatives and never publishes. `status` includes retained checkpoint stages and asset-attempt counts.

## Affiliate offers

Copy `examples/offer.example.json` into `offers` and replace placeholders. Enable an offer only after approval, with a real tracking URL, program-terms URL, matching topic tags and permitted page IDs. Both `enabled` and `approved` must be true.

Use `page.topic_tags` for predictable relevance matching. The example `affiliate_every_n_posts` is five: at most one promotional opportunity per five generated posts, subject to eligibility. Commission rates and payout promises are not invented.

When several currently approved, enabled and unexpired offers have **the same highest tag overlap**, selection rotates using up to 30 earlier promotional posts from that page: favor the least-used matching offer, then the one used longest ago, then the smallest stable offer ID. Ready drafts and ambiguous in-flight publications count toward rotation; known missed/blocked posts and future slots do not. A stronger content match always wins regardless of rotation, and pages never share offer history. This is deterministic editorial distribution, **not** a prediction of commissions or an automatic sales optimization. Already saved offer snapshots and publication eligibility checks are unchanged.

`valid_until` accepts an ISO date, valid through that UTC day, or a timezone-aware timestamp. Missing expiry means eligible until disabled; set an explicit review/expiry date for real offers. Expired or revoked offers are held at publication and removed from live destination links.

Only enable redirects, UTM parameters or a sub-ID if the program permits them. The original URL stays untouched by default. With redirects disabled, bio/context pages serve direct links and local offer-request counts are unavailable; program attribution may still work.

Promotional captions begin **Ad — I may earn a commission if you buy through this link.** Images carry an ad label. The publisher requests Meta's Paid partnership label through the implemented Facebook Login route; unsupported affiliate publishing routes are blocked. Account-specific eligibility needs live validation.

Add `https://YOUR_DOMAIN/pages/operator-daily` to the Instagram bio. Each published card links to `/posts/POST_ID`, which presents its original context, image, source, photo credit and any currently eligible matching offer. `/read/POST_ID` opens only the saved source in the page's allowed domains; `/go/POST_ID` serves a permitted affiliate redirect. Disabled pages and unpublished context pages are not public. Caption URLs are not treated as the conversion path.

## Run on your VPS

The deployment files target a Linux VPS. No server deployment or Docker image build has been performed for this delivery.

```bash
docker compose up -d --build
docker compose exec worker python -m faceless_ig --config /app/config.json doctor
docker compose exec worker python -m faceless_ig --config /app/config.json status
docker compose logs --tail 100 worker
```

Start with publication disabled. The web preview listens on loopback port 8181. Set `PUBLIC_DOMAIN` and `public_base_url`, point DNS to the VPS and make ports 80/443 available. Use an existing reverse proxy if one already owns those ports; otherwise enable Caddy:

```bash
docker compose --profile public up -d
docker compose exec worker python -m faceless_ig --config /app/config.json doctor --live
docker compose exec worker python -m faceless_ig --config /app/config.json queue
# Select an existing generated 16-hex-character post ID from queue:
docker compose exec worker python -m faceless_ig --config /app/config.json probe-media POST_ID
```

`doctor --live` reads identity and publishing quota and compares an existing saved account binding. Its binding lookup is read-only: it never creates or migrates a database or binds a new account. It does not publish, prove every scope, validate image retrieval or establish branded-content eligibility. Its `ready_for_live` field describes those checks; read `remaining_live_verification` too.

`probe-media POST_ID` separately performs a **read-only** external HTTPS GET for a specifically selected existing generated post. Run it from the worker host after configuring public DNS and HTTPS, while publishing remains disabled. It compares the entire response with the saved JPEG (SHA-256), requires HTTP 200 without a redirect, `image/jpeg`, a fully decoded 1080 × 1350 RGB JPEG, and a bounded transfer. It refuses local/private DNS destinations, pins a validated public IP for the TLS connection, and retains TLS certificate validation for the original hostname. It does not create the database, alter the queue, generate or publish a post, contact Meta, or prove Meta's separate network can reach your host. A failed probe exits nonzero with a sanitized diagnostic; repair the public origin, HTTPS, proxy or file and rerun. Finally, perform a separately authorized real-account publication test, including the paid-partnership label for affiliate posts, before enabling unattended publication.

After commissioning, enable both publication switches. Configuration reloads each tick. Changing `data_dir` requires restarting; changing `.env` requires recreating the worker:

```bash
docker compose up -d --force-recreate worker
```

For local operation, export credentials first, then run `python -m faceless_ig --config config.json run --once`. The same prefix accepts the commands below.

## Operator commands and recovery

Commands follow `python -m faceless_ig --config config.json`. Replace capitalized identifiers with real values.

| Command arguments | Purpose |
|---|---|
| `doctor` / `doctor --live` | Configuration checks / additional read-only Meta checks |
| `probe-media POST_ID` | Read-only, bounded HTTPS verification that a generated JPEG is publicly retrievable byte-for-byte; no Meta request |
| `status` | Heartbeat, last tick, missing configuration, pauses, budgets, queue, checkpoints and retry jobs |
| `status --healthcheck` | Successful exit when the completed-tick heartbeat is recent |
| `queue` | Stored post IDs, slots, states, offer IDs and media IDs |
| `pause` / `resume` | Persistently pause or resume autonomous worker activity globally |
| `pause --page PAGE_ID` / `resume --page PAGE_ID` | Persistently pause or resume one page |
| `report --output report.json` | Full report export; `.csv` gives a compact per-post metrics table |
| `sync-insights` | Explicit read of eligible published-post metrics |
| `reconcile POST_ID --media-id MEDIA_ID` | Verify and bind an existing remote post; stop the worker first |
| `retry-blocked POST_ID` | Release a definitively rejected unpublished post within its publishing window; stop the worker first |
| `backup --output backups/state.zip` | Consistent state/media archive at a new filename; stop the worker first |
| `inspect-backup backups/state.zip` | Validate an archive without installing it; no configuration or credentials required |
| `restore-backup backups/state.zip --destination restored-data` | Validate and restore into a new/empty directory, globally paused; no configuration required |
| `repair-exports` | Rebuild missing/outdated caption and JSON derivatives across full history; safe alongside the worker |
| `import-commissions commissions.csv` | Import actual affiliate transaction snapshots |
| `serve-dev --port 8181` | Local-only media and bio preview |

Pause state survives restarts. Global resume does not clear individual page pauses. A pause takes effect at the next applicable worker check; in-progress work may complete. Explicit operator commands are separate from the autonomous loop.

**Worker health means heartbeat freshness, not successful generation or publication.** A paused or unconfigured worker can have a healthy heartbeat. Inspect missing credentials and last-tick results in `status`. The web `/healthz` check measures responsiveness. Docker health status alone does not guarantee automatic recovery. Automatic email/Slack alerts are not included.

Run one worker per data directory; do not scale replicas against shared SQLite state. Due publication is checked before generation and again afterward with a refreshed clock. Old queued slots become missed after the grace window.

### Recovering publication

Publishing intent and container identity are persisted before the external write. An uncertain timeout becomes `publish_unknown`. Read-only reconciliation uses container state and the exact saved caption, including its unique post reference. A known published container without an identified media ID remains `published_unresolved`. Absence from the latest media listing does not prove failure. An unsettled publication holds further publication for that page.

The publication grace deadline is rechecked after slow API preparation and after committing intent, before submitting the public write. A request that has not been sent can become `missed`; a pause after intent returns its container to `container_ready`. Requests already sent and remote evidence of publication continue through reconciliation even after the deadline. A local deadline check cannot control how long an already-submitted remote request takes to complete.

`reconcile` verifies the actual remote media ID, configured account, stored binding, remote owner and full caption/reference before updating state. It never creates another post. `retry-blocked` only applies after repairing a definitive rejection, while the lateness window is open. It clears the old container for rebuilding and reruns normal identity, offer and publication checks. It cannot release an ambiguous publication. Do not delete queue rows to retry them.

**Stop the worker before reconciliation, blocked-post retry or backup.** These commands acquire its exclusive lock; pausing does not release it. Use Docker `run` while the worker service is stopped, rather than `exec`. For example:

```bash
docker compose stop worker
docker compose run --rm worker --config /app/config.json backup --output /app/data/backups/before-maintenance.zip
docker compose start worker
```

For reconciliation or retry, replace `backup --output ...` with that command's arguments. Choose a new backup filename each time. Backups contain a SQLite backup-API snapshot, media, exports, cached photos and a SHA-256 manifest. Before installing the final archive, creation runs the full restoration validator, including photo references, decoded images, managed exports, schema and archive limits. Success returns `restore_validation: true`; failed validation leaves no final archive and preserves source data. Validation needs temporary extraction space. Repair corrupt assets or use `repair-exports` for invalid derivatives before retrying. Configuration and credentials are excluded; preserve them separately and privately. Copy completed backups off-host.

### Inspect and restore a backup

These commands run without `config.json` or live credentials:

```bash
python -m faceless_ig inspect-backup backups/state.zip
python -m faceless_ig restore-backup backups/state.zip --destination restored-data
```

Inspection validates archive paths, manifest hashes and sizes, supported SQLite schema/integrity, record references and media before reporting summary metadata. Checksums detect corruption; they do not authenticate who created an archive. Restore performs the same checks in staging, then installs into a new or truly empty directory. It does not merge with or overwrite existing state. A destination containing a worker lock is also refused. Concurrent restores to the same destination are locked.

Restoration preserves queue IDs, publication/uncertainty states, account bindings, commission records and histories. Known media/photo/export paths are rebased to the destination, a restore audit event is appended, and the global pause is set. No publication or automatic resume occurs. Restore configuration and credentials separately, point `data_dir` and any service volume mount at the restored directory, inspect `status`, `queue` and `report`, and check account identity before explicitly resuming. Do not run the old and restored workers for the same Instagram page.

The validator accepts supported legacy schemas through the current schema, rejects future/unknown structures, and enforces archive size/count limits. A restore failure leaves existing data untouched. Keep the original archive and configuration backup until the restored installation is checked.

## Insights and business reporting

Insights are **off by default**. After confirming permissions and supported metrics, set `insights.enabled` to true. The example collects `reach`, `saved` and `shares` at most every six hours per post, with a 30-day lookback and at most six posts attempted per pass. Posts need a known published media ID and matching account ownership. Failures have persistent cooldowns.

`sync-insights` requests collection even when scheduling is disabled. It still respects collection intervals, retry deadlines and per-pass limits; it does not force every post to refresh immediately.

```bash
python -m faceless_ig --config config.json sync-insights
python -m faceless_ig --config config.json report
python -m faceless_ig --config config.json report --output report.json
python -m faceless_ig --config config.json report --output report.csv
```

Snapshots retain timestamps and history. Reports use the latest observed snapshot instead of summing cumulative counters. Missing metrics remain `null`/unknown; returned zeros remain observed zeros. Ratios require known positive denominators. Missing measurements do not establish no reach or engagement.

The report now includes per-post `source_url`, normalized `source_domain`, saved `template_id` and `background_kind`. Legacy posts without saved layout metadata show `null` rather than an invented template. Only the current bound Instagram media ID contributes insights: superseded-media observations remain in history but are not presented as current-media performance.

`insights_status` is **current** when the latest matching-media snapshot is no older than 24 hours, **stale** when older, **never_observed** when no snapshot exists for a published post with media ID, or **not_applicable** for other queue states. `insights_age_hours` and `insights_coverage.by_page` / `by_page_template` document observation freshness. The Python `build_report(..., insights_stale_after_hours=24)` function accepts a whole-hour threshold between 1 and 8760; the CLI uses 24. Freshness refers to the stored observation, not the present engagement level or successful retrieval of any particular metric.

For each observed metric, `metric_observation_state` differentiates `observed_zero`, `observed_nonzero`, `unavailable` (explicit provider null), `not_requested` (missing from the snapshot), and `never_observed`. Snapshot age and metric state are **independent**: an old zero remains a stale observed zero, not a current zero. Aggregated coverage is by page and saved template **only for published posts with a media ID**, and is not a performance ranking. JSON and CSV exports include this context. CSV also retains its formula-injection protection. Observed data cannot establish a winning creative, causal lift, unique visitors, live results or affiliate conversions.

### Public reading-list performance

The root reading list and `/pages/<id>` now select at most **30** published posts from enabled pages in SQLite, ordered by scheduled slot (newest first) and post ID as a deterministic tie-break. The query validates JSON drafts **before** applying the limit, so unpublished posts, disabled pages, and corrupt legacy payloads do not consume visible-card slots. It requires SQLite JSON functions (`json_valid` and `json_type`), available in modern SQLite builds. Individual-post source and affiliate approval checks are unchanged.

### Context-page and outbound-request measurement

`funnel_tracking.enabled` defaults to `true`, preserving permitted redirect counting while adding aggregate `post_view`, `source_click` and `offer_click` requests. Set it explicitly to `false` to stop new counts, including legacy redirect records; links continue to work and previous observations remain stored.

The application stores aggregate counts and observation times, without IP addresses, cookies, visitor fingerprints, referrers or user-agent values. Hosting access logs are separate. HEAD requests, obvious crawlers, prefetch/prerender/preview requests, and requests expressing DNT or Global Privacy Control are excluded. Counts still represent accepted requests, not unique people or purchases.

The JSON report's `funnel` section records coverage periods and, per post, `current_period_requests`, availability reasons and `recorded_requests_across_tracking_periods`. Coverage starts when a running component observes enabled tracking, not when an older post was created. Disabled or unobserved periods and current counters for unpublished posts remain unknown; previously recorded observations are retained separately. For an eligible published post, an active-period zero means no accepted requests recorded in that interval. Coverage describes observed configuration, not guaranteed web uptime or every visitor. Direct-link affiliate requests remain unknown because they bypass the local redirect.

A temporary counting/database error no longer blocks an otherwise valid context page or eligible outbound redirect. The public server records a sanitized `funnel_observation_failed` warning with the failing operation and exception **type only**, without exception text, URL, IP or request fields. Such failed requests are **not** added to counts or legacy click records; investigate the warnings before interpreting periods with low or zero counts. Request-count coverage is best effort and does not guarantee completeness during a storage outage.

Historical redirect requests stay in `observed_click_requests`; their full lifetime coverage is unknown. The report does not invent old page/source counts or derive conversion rates from unlike Instagram, web and commission windows. Commission-per-click yield remains unavailable where those windows cannot be aligned. Source/pillar/angle and within-page offer comparisons remain descriptive. No per-post sale attribution is claimed without a usable program post reference.

### Commission CSV and corrections

Run `import-commissions commissions.csv` with real transaction data. The required v0.1 columns remain supported; optional `network` and `updated_at` are recommended:

```csv
external_id,post_id,amount,currency,status,network,updated_at
```

| Column | Meaning |
|---|---|
| `external_id` | Actual provider transaction ID |
| `post_id` | Published local affiliate post with known media ID and approved saved offer |
| `amount` | Nonnegative decimal currency units, at most two decimal places |
| `currency` | Uppercase three-letter code; currencies stay separate |
| `status` | `pending`, `approved`, `paid` or `reversed` |
| `network` | Stable lowercase provider slug, such as `partner-network`; omitted values use `legacy` |
| `updated_at` | Provider's timezone-aware ISO timestamp, such as `2026-10-26T18:00:00Z` |

A provider transaction updates its record instead of duplicating revenue. Namespaces separate colliding provider IDs. Keep a transaction's namespace consistent: v0.1 records remain `legacy`; changing their namespace identifies a different record.

Imports validate the full file and apply accepted changes atomically. Post, offer, network, provider ID and currency cannot be reassigned. Older snapshots are ignored. Amount corrections and status downgrades require a newer timestamp. Once a transaction has a timestamp, subsequent state changes require a newer one too. Without timestamps, unchanged amounts can advance through statuses. Accepted changes retain audit history; identical reimports do not duplicate history or revenue.

A reversal changes transaction status. Enter its nonnegative magnitude, not another negative cashflow. Paid totals exclude reversed transactions; reversed amounts appear separately. `paid` means the provider reports payment, not independently verified bank receipt. Invalid legacy attribution is surfaced and excluded from revenue totals.

Reports include source, pillar and angle context. Offer comparisons stay within one page and currency. Each offer needs at least five published posts and three provider-reported paid transactions, and at least two offers must qualify. These are operational review gates, not statistical significance tests. Rankings are descriptive and never automatically change offers, budgets or posting strategy. Affiliate transaction fetching remains a manual CSV integration.

## Upgrade from v0.1 or v0.2

1. Preserve old code, configuration, credentials and the entire data directory or Docker `state` volume. On v0.2, stop the worker and use its `backup` command, then stop the web service before replacing code. On v0.1, stop all writers, including worker and web, before making a filesystem copy. Preserve media with SQLite state.
2. Replace code while retaining settings and state. Keep the same Compose project name and existing volume; a different project name can create empty state. Do not run `docker compose down -v`.
3. Merge desired example configuration fields. Configuration schema `version` remains `1`; application release is `0.3.1`. This patch does not change the v0.3 database schema. Retain page IDs, account IDs, expected usernames and credential variable names. Keep publication disabled and insights off during upgrade checks. Old configs retain the original creative layout; the new example opts into all three. Set `funnel_tracking.enabled` explicitly if you want to disable its default aggregate counting.
4. Opening existing state applies additive changes, preserving post IDs, slots, source history, captions, container/media IDs, account bindings, clicks, commissions and their history. New checkpoints and tracking observations start from actual work/observation, not fabricated historical values. Existing commission IDs retain their namespaces, including `legacy` for v0.1 imports.
5. Run `doctor`, `status`, `queue` and `report`. Inspect account configuration and existing uncertain publications; upgrading does not reset them. Review legacy commission attribution issues.
6. Restart services, confirm heartbeat and queue, and re-enable publication after commissioning checks. Configure insights separately and create a v0.3 backup. If moving hosts, restore into a new directory with the validated restore command, inspect the paused state, and resume explicitly.

Consult the migration verification record and back up actual state before upgrading. A different Instagram account needs a new page ID, not removal of an existing binding. Restoring or upgrading never authorizes replaying an uncertain publication.

## Integration boundary and scope

This can run as a VideoStudio sidecar. JSON exports contain caption, source, image path, page ID, offer ID, slot, editorial metadata and selected layout. Atomic export repair keeps these derivatives recoverable from the saved queue. An orchestrator can consume them or call Python functions.

It has not been merged into `connorodea/video-studio` or connected to its API, worker, UI, database or tenant model. Do not run competing publishers for the same page/slot. Integrations should reuse the host application's job ownership and credentials.

This release creates single-image feed posts. Reels, carousels, account creation, automated DMs, comment engagement, mass following, affiliate enrollment, automatic affiliate transaction imports and automatic performance-driven strategy changes are outside its scope. It does not fabricate followers, testimonials, revenue, approvals or connections.

Implementation is original. Bundled DejaVu fonts include their license. Pexels photos retain attribution. See [docs/platform-research.md](docs/platform-research.md) and [docs/content-provider-notes.md](docs/content-provider-notes.md) for official API and disclosure references.
