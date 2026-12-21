# Resolve backend handoff

Status on 2026-11-06: experimental, not production-ready. Work is in the `codex/resolve-bridge` worktree. No Resolve mutation or public agent/API integration is enabled by default. The API, MCP, session and permission interfaces are owned by the parallel `feat/agent-video-api` lane.

## Implemented and tested

- `resolve_bridge` and `resolve_mcp_adapter` provide narrow connectivity and selected read-only upstream operations. Resolve Studio 21.2.0.5 version and version-support queries were verified live. Project identity and render format/codec reads have mock tests only.
- The installed scripting reference is inventoried by `resolve_api_catalog`; the count is documentation coverage, not working FilmFusion API coverage.
- `TimelineExecutor` has a disabled-by-default mock-tested timeline-create path. The cooperating file lock does not prevent another Resolve client from switching projects.
- `ResolveJournal` and `ResolveJobTimelineJournal` implement an experimental attempt ledger, optional versioned recovery intent, duplicate rejection, tenant-scoped readback and job-scoped reservation/completion. A provisional migration remains on the old base. SQLite and a fresh private PostgreSQL 17 test database exercised the migration, concurrency and job binding. Unbound completion rejects attempts with a current job binding, but deleting a job sets its ID to NULL, making orphaned attempts indistinguishable from unbound attempts. The guard does not protect those orphaned attempts. Do not use either path until durable binding and orphan handling are designed and tested. Tests do not prove a real Resolve edit happened, that an outcome is correct, or that the job system provides a worker fence.
- `resolve_render_plan` validates a path-free intent; it does not render, authorize assets or prove a codec is supported.
- `AGENT_HARNESS_RESEARCH.md` compares harness options and records the existing separate Hermes orchestrator. No harness was integrated into FilmFusion as part of this work.

Latest focused check: `PYTHONPATH=src /Users/connorodea/Developer/FilmFusion/.venv/bin/python -m pytest -q tests/test_resolve_*.py`: 132 passed, one opt-in PostgreSQL test skipped, one live test deselected. Targeted Ruff checks passed. The PostgreSQL test passed separately against an isolated private database. The full repository suite and target deployment were not validated in this worktree.

## Integration blockers

1. The AnimationUnlimited unification PR #143 and ownership mapping are unresolved. Coordinate the actual project and asset model with Claude's owner through Gitamesh before implementing authorization or importing media.
2. Establish and verify isolated Resolve instances and project libraries. A local lock and `-nogui` do not isolate clients or prevent manual project switches. Never expose the upstream stdio service directly to tenants.
3. Connect authenticated tenant, job, project and asset identities through the existing services, add database-enforced cross-tenant integrity, and reparent the provisional migration onto the current migration chain. The current application checks alone are not a tenant boundary.
4. Define worker leases/fencing, job cancellation and reconciliation of uncertain remote effects. Job cancellation is checked at reservation only; neither a timeout nor a stale heartbeat proves Resolve stopped. Do not retry an uncertain operation automatically.
5. Test changes and renders in a disposable, controlled project on an isolated instance, verify resulting media and cleanup, and only then consider runtime/API integration through the owning lane. Do not touch existing user projects.

See `RESOLVE.md` for detailed coverage, provenance and limitations. All work in this handoff requires review; no production release, merge, or publishing is authorized by this document.
