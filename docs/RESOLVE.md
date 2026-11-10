# DaVinci Resolve integration

FilmFusion can check a local DaVinci Resolve connection without opening or changing a Resolve project:

```sh
python -m video_studio.resolve_bridge
python -m video_studio.resolve_api_catalog
```

This first slice supports macOS with Resolve's bundled `ResolvePython` interpreter. Use `--interpreter` to select a different local interpreter. It returns JSON and exits nonzero if Resolve or its scripting bridge is unavailable. Resolve must be running and external scripting must be configured for local access. This probe does not modify projects or expose Resolve to remote clients.

On 2026-11-05, this Mac reported DaVinci Resolve Studio 21.2.0.5 through the bundled scripting API. Blackmagic's [Studio feature list](https://documents.blackmagicdesign.com/SupportNotes/DaVinci_Resolve_Studio_21_Features.pdf) identifies the scripting API as a Studio feature for current releases. Check licensing and deployment terms for each host; this local check does not establish production licensing for a service.

Blackmagic's bundled scripting reference documents media import, timelines, render jobs, and other operations. Those features are not implemented by this probe. A production editing worker requires explicit tenant-to-project isolation, controlled file paths, serialized access to Resolve's global current-project state, durable job and render recovery, cancellation, and a tested license/deployment model. Never expose raw scripting or network access to tenants. Validate edits and rendered output in a disposable project before enabling it.

The catalog command parses the installed Python type reference without executing it and lists public methods by object class. Resolve 21.2.0.5 on this host lists 530 distinct methods across 16 classes. This is an interface inventory, not a claim that the methods have been implemented or tested. Fusion's separately documented API needs its own coverage inventory. Use this catalog to track version drift as the abstraction grows.

The catalog can compare the locally installed stub to an audited upstream stub:

```sh
python -m video_studio.resolve_api_catalog --compare /path/to/audited/davinci-resolve-mcp/docs/reference/DaVinciResolveScript.pyi
```

On 2026-11-05, this comparison found 530 method names in the installed 21.2 stub and 410 in the upstream stub at commit `cb4950bb29f4b694b8b22c529c17ba9b47235e45`. All 410 appeared in the installed stub; 120 appeared only in the installed stub. This compares names, not runtime behavior, version history, or upstream wrapper coverage. A name absent from the upstream stub may still be supported by other upstream code. Verify signatures and implementations independently.

`video_studio.resolve_capabilities.capability_report()` compares the installed inventory with the current integration surface. Its statuses distinguish probe-only methods from methods that are not implemented. It advertises no methods as agent-callable until a tenant-safe endpoint and its tests exist.

## Finishing studio renders

A studio render always writes `output.mp4` with ffmpeg first. With `VS_RESOLVE=true`, the job then asks DaVinci Resolve to finish the same cut (`edit.fcpxml`) in a throwaway project. Resolve's MP4 replaces `output.mp4` only if it passes the same length and size check as the ffmpeg render. If Resolve is not installed, not running, refuses scripting, fails, or times out, the job keeps the ffmpeg video and succeeds.

The job result records which finisher ran: `finisher` is `"resolve"` or `"ffmpeg"`, and `finisher_reason` says why ffmpeg ran. Resolve is off by default (`VS_RESOLVE` unset or false), so a deployment without Resolve needs no setup.

Each job copies its uploaded media into the job folder (a hard link when possible), and the FCPXML points at that copy with an absolute path. `finish_with_resolve` only imports media inside the job directory, so real jobs reach Resolve. The finish step is covered by a fake Resolve driver in the tests, not by a live render. The render size is passed to Resolve, so the MP4 matches the ffmpeg video.

## Upstream MCP evaluation

The user-provided [DaVinci Resolve MCP server](https://github.com/samuelgursky/davinci-resolve-mcp) is a promising integration candidate. Reviewed commit `cb4950bb29f4b694b8b22c529c17ba9b47235e45` on 2026-11-05. Its root license is MIT; its Python server uses the MCP SDK, and other components have separate dependencies. Review transitive licenses and preserve required notices before distributing any copied code.

The upstream README reports 37 compound and 390 granular tools, plus advanced offline tools. It reports its own API coverage and live tests against specific Resolve versions. These are upstream claims, not FilmFusion verification, and the upstream method count is not directly comparable to our installed 21.2 stub inventory. The README describes a local stdio server without built-in multi-user authentication. Its tool annotations and safety checks do not establish FilmFusion tenant authorization or isolated project ownership.

`video_studio.resolve_mcp_adapter.ResolveMCPAdapter` is an initial, explicit client for the upstream `resolve_control` actions `get_version`, `check_version_support`, and `describe_api`. It accepts an already connected MCP session and has no generic dispatch method. On 2026-11-05, a local stdio session using the reviewed upstream revision returned `DaVinci Resolve Studio` and `21.2.0.5` through the adapter; version-support and signature lookups for `TimelineItem.SetSpeed` also completed. Version-support answers reflect upstream's recorded evidence, and `unknown` must not be treated as available. Signatures describe the upstream stub, not proof the method works on this installation. These checks do not validate editing or rendering. The adapter is not wired into the API or exposed to agents. Before enabling mutations, pin the actual deployed upstream revision; audit dependency licenses, tool side effects and version compatibility; implement a per-tenant worker boundary, job serialization and recovery; and verify operations on a disposable Resolve project.

The opt-in live test requires an audited upstream checkout, its dependencies and an already-running Resolve instance. The upstream server can start Resolve if it is not running; check that it is running first. For example, after verifying the checkout revision and environment:

```sh
RESOLVE_MCP_SERVER_DIR=/path/to/audited/davinci-resolve-mcp \
  PYTHONPATH=src python -m pytest -q -m live tests/test_resolve_mcp_adapter.py
```

The test disables the upstream update check, passes a minimal environment to the MCP process, and invokes only `get_version`, `check_version_support`, and `describe_api`. It does not provide tenant isolation or test edits.

## Timeline creation intent

`CreateTimelinePlan` validates an intended timeline name, ordered media-pool IDs and project ID, emits the pinned upstream `create_timeline_from_clips` argument shape with `if_exists="fail"`, and computes a stable intent fingerprint. It is a plan only: it does not authorize assets, verify the active Resolve project, call MCP, or create a timeline. The fingerprint must be bound to a tenant and durable job; it does not by itself make an operation idempotent. The MCP request does not contain the project ID, so an executor must hold the worker boundary and verify the active project before any mutation. A timeout or transport failure can leave a timeline created; reconcile the actual project before retrying. No timeline creation is enabled by this plan.

`resolve_mutation_state` defines fail-closed transition rules for a single proposed mutation attempt: once dispatched, an unknown outcome cannot be dispatched again; reconciliation must record evidence before the attempt is marked applied or not applied. These are pure rules, not a journal or verification mechanism. The existing job service must persist transitions atomically, scope them to the tenant, and independently verify evidence. Until that integration and cancellation fencing exist, these rules do not make it safe to execute edits.

An experimental `TimelineExecutor` can send that plan to the upstream MCP server when a caller explicitly supplies an authorizer and journal. It takes the cooperative lock, checks authorization and current project identity, records dispatch, calls the timeline tool once, and records either the returned ID or an unknown outcome. It waits through caller cancellation while the operation or result recording settles. The implementation has mock tests only and has never created a timeline in Resolve. It is not wired into the API or agent tools. The authorizer is an interface, not a production implementation. The lock cannot stop another app or human switching the current project; a transport error or process failure can outlive the request. Do not enable this executor for production until an isolated Resolve instance, real tenant-scoped authorization, durable atomic journal, reconciliation and controlled-project live tests are in place. A successful MCP response is not independently verified output.

The executor rejects mutations by default. An explicit experimental flag exists for isolated tests, but it is not an authorization or isolation boundary; the underlying private transport is still callable by trusted Python code.

If cancellation arrives during the dispatch reservation, the executor holds the lock until the reservation finishes. It does not call Resolve. An admitted reservation is recorded as unknown before cancellation is propagated; a failed or interrupted journal operation remains uncertain and requires reconciliation.

If cancellation arrives while an unknown outcome is being recorded, the executor retains that signal in the raised error, including when recording itself fails. This behavior is covered by mock tests; it does not recover a lost process.
The same signal is retained when result persistence fails after cancellation, or when the unknown record fails after a cancelled reservation.

`ResolveJournal` is an experimental SQLAlchemy-backed attempt ledger for the journal interface. It reserves `(tenant_id, operation_id)` once, rejects duplicate dispatch, and permits only a dispatched attempt to be marked applied or unknown. Database constraints reject invalid states, inconsistent timeline IDs and incorrectly sized fingerprints. Tenant IDs are UUID foreign keys to `tenants.id` with cascade deletion; the journal still does not authenticate callers. A tenant-scoped read returns one attempt for inspection, including its stored fingerprint and outcome. A record still marked dispatched after a crash must be treated as uncertain, not retried blindly. The journal does not install its own table. Tests use a dedicated temporary SQLite database, including concurrent reservations, foreign keys and restart of the journal object. On 2026-11-06, the provisional migration was applied to a fresh isolated PostgreSQL 17 database; `alembic check` passed, as did an opt-in PostgreSQL test for concurrent dispatch and tenant-scoped readback. No shared application database was used. The migration parent must be reconciled with the current main migration chain before integration. Integration with FilmFusion's job transactions, recovery after worker crashes, and reconciliation of unknown outcomes remain unverified. A duplicate is rejected even when the request fingerprint changes. Do not enable it as a production journal until those gaps are addressed.

The journal also supports bounded, tenant-scoped pages of dispatched and unknown attempts for internal inspection. A dispatched attempt may still be active; this list does not identify crashed workers or authorize retries. Paging is not a consistent snapshot, so callers must rescan and use a separately designed worker-ownership and reconciliation process.
The journal can atomically persist an optional versioned timeline recovery intent alongside an attempt. The executor supplies this record; older or direct callers can omit it. A tenant-scoped read returns the stored record for inspection. Production job processing and authorization are not wired to the executor. `ResolveAttemptSnapshot.validated_recovery_plan()` checks the record and compares its fingerprint to the attempt; a bad record remains inspectable but cannot be reconstructed by that method. The fingerprint detects inconsistent intent but is not a signature, tenant authorization, or evidence of a Resolve outcome. Reconstructing a plan must never cause an automatic retry. Recovery-intent storage and the job-link schema passed tests on an isolated PostgreSQL 17 database. The provisional migration still needs to be rebased onto the current chain before integration.

`dispatch_for_job` is an experimental journal operation that locks an existing job row and reserves an intent only if the job belongs to the supplied tenant, is running, has not been cancelled, and is not purged. It stores the job ID and intent in the same transaction as the attempt. Deleting the job clears the link but keeps the attempt. Tenant ownership checks are application-level; the database foreign key alone does not enforce that both rows have the same tenant. `ResolveJobTimelineJournal` can be injected into the experimental executor and binds dispatch and terminal updates to one job; tests exercise this with mocked Resolve calls. There is no runtime wiring. This does not authorize Resolve projects or media, prevent a stale worker from continuing, or prove isolation. SQLite tests cover job and tenant checks; an isolated PostgreSQL 17 database passed migration, Alembic check, tenant check, concurrent reservation and job-bound journal tests.

Job cancellation is checked when the reservation is committed, but a cancellation requested afterward is not polled by this executor and cannot establish that a remote call stopped. The separate asyncio cancellation tests concern cancellation of the local caller, not changes to a job's `cancel_requested` flag. A production worker needs a defined cancellation protocol, a way to fence stale workers, and outcome reconciliation before retry.

Concurrent attempts to record conflicting outcomes were tested on isolated SQLite and PostgreSQL 17 databases: exactly one transition succeeded. This only tests the ledger's atomic update; it does not establish which outcome is correct or fence a running worker.

`resolve_render_plan.RenderPlan` is a path-free render intent with project, timeline, destination asset and requested profile, plus a versioned fingerprint. It does not choose a filesystem path, authorize any resource, check local codec availability, submit a render or verify output. Its profiles are requests, not claims that Resolve supports them. Tests cover intent validation and fingerprint binding only. No render worker or public API uses it.

### Host isolation requirements

The installed Resolve scripting README documents Local and Network scripting preferences. Network mode listens on port 1144 and uses dynamically allocated return ports; it is not a tenant authorization layer. Keep the scripting endpoint inaccessible to tenants and untrusted workloads, and validate network controls for both directions on the target host. The README also documents `-nogui`; headless mode disables the UI but does not itself isolate a project library, user account, filesystem, or scripting endpoint. A future worker must establish those boundaries independently and verify that another client cannot change its current project. We have not verified concurrent isolated instances, licensing, or deployment behavior.

The same README states that Studio-only functions, insufficient system capability, and missing Extras can make scripting operations fail. Capability discovery must report actual availability and errors; a documented method or selected profile is not proof it can run. Reference: `/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/README.md` on the tested Resolve 21.2.0.5 installation.

The internal read worker can inspect the current project's advertised render formats and codecs using upstream `render` read actions. It checks the expected project first and holds the cooperative lock, but cannot prevent a non-cooperating client changing the project. These calls have mock tests only and do not establish tenant ownership, successful encoding, or profile availability. They are not exposed to the API.

## Worker coordination

`video_studio.resolve_worker_lock.resolve_worker_lock` provides a cooperative host-local file lock for worker processes using the same Resolve instance. Workers must all use the same lock file in a trusted local directory. A busy worker fails after the configured timeout. The lock rejects symlinks, shared-permission files, and files not owned by the worker user; it releases when the context exits or the process ends. Tests exercise contention across processes.

`ResolveReadWorker` uses this lock for the existing read-only MCP calls. It is not connected to a durable worker or public API. The lock does not stop manual edits or other tools that do not take it, and it does not provide tenant authorization or distributed locking. Never use it as the only isolation control. Cancellation can release the caller's lock while an MCP server continues a tool call; mutation support must first keep ownership until the actual tool finishes or reconcile its outcome before another operation starts. The existing FilmFusion agent and video-editing API lane owns the public interface and permission model; integrate through that lane rather than creating a second one.

`settle_before_cancellation` is an unwired helper that waits for a local operation to finish even if its caller is cancelled, then reports whether cancellation was requested. Tests show a cooperating local lock can remain held during that wait. If the operation raises or is itself cancelled, it reports an unknown outcome and retains whether caller cancellation occurred. The eventual caller must durably record the result before honoring cancellation. A transport error, process crash, repeated cancellation during persistence, or remote work that continues after a disconnected response can still leave the outcome unknown; this helper does not solve those cases or authorize execution.

The read worker can compare the current Resolve project ID with an expected ID. This local read is unit-tested with a mock MCP session and has not been verified against a live project. It releases the lock immediately after the comparison, so it is not a guard for a later mutation: the current project can change between calls. Future mutation execution must enforce tenant ownership and recheck project identity within the same held worker boundary as the mutation, while accounting for non-cooperating clients.
