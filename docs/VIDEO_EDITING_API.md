# Combined video editing API: architecture direction

Status: design in progress. No Resolve editing or render operations are enabled by this document.

## Product boundary

Offer an agent-accessible editing API backed by FilmFusion's existing job, media and agent services, AnimationUnlimited's animation capabilities when the unification branch lands, and an optional DaVinci Resolve worker. Clients request editing outcomes through typed operations; they do not choose arbitrary Python, native object methods, paths on the worker, or network destinations. Each operation advertises its provider, inputs, output, availability, and tested version. API support must be based on implemented and tested operations, not the installed Resolve method count.

## Candidate capability areas

| Area | Existing evidence or planned provider | Remaining work |
| --- | --- | --- |
| Jobs, media and rendered files | FilmFusion has tenant-scoped job APIs and workers. | Define edit-project and asset ownership, resumability, and compatibility with long editing jobs. |
| Captions, clips, transcripts and editing | FilmFusion has caption and editing modules; parallel lanes are adding features. | Reconcile current branch ownership and actual merged behavior before creating shared APIs. |
| Animation | AnimationUnlimited unification is in a separate active branch. | Verify the merged contract and connect animation artifacts as assets or timeline operations. |
| Resolve projects, timelines, clips, color, audio and renders | The installed Resolve Studio scripting reference documents an extensive object API. | Implement typed operations in tested slices; document version and license limits. Fusion has a separate interface. |
| Features absent from Resolve scripting | Use FilmFusion-native processing or optional providers as appropriate. | Define specific gaps with evidence; do not infer a gap from an API method name alone. |
| Agent tools | FilmFusion already has tenant-scoped agent tools and grants. | Expose only explicitly implemented operations through the existing authorization and audit model. |

## Worker and job model

The API authenticates a tenant, validates a typed request and asset IDs, persists an idempotent operation, and dispatches to a worker. The worker resolves only authorized assets into an isolated workspace and invokes the selected engine. Resolve has mutable global current-project state, so each instance must process one controlled job at a time. Do not give tenants or model output arbitrary access to its scripting endpoint. Persist job intent, engine version, project identity, operation results and render IDs so recovery can distinguish completed effects from pending effects. Cancellation must be explicit and tested.

Do not treat a timeout as proof that an edit or render did not occur. Reconcile engine state before retrying, particularly for imports, exports and publishing. No path supplied by a tenant should be passed through to the worker without asset authorization and workspace containment. Validate exported media and preserve originals and edit history.

## Delivery sequence

1. Inventory and version the Resolve and Fusion interfaces. Classify each supported operation by input, output, side effects, permissions, recoverability and tests.
2. Build a local worker boundary and disposable-project integration tests, then implement project, media, timeline and render operations.
3. Connect the unification lane and expose typed tenant-scoped endpoints and agent tools only after worker controls and isolation tests pass.
4. Add FilmFusion-native capabilities for confirmed gaps and test end-to-end editing and render output on the target deployment.

Production readiness additionally requires operational recovery, observability, security, capacity and licensing evidence. A successful local connection does not establish production readiness.
