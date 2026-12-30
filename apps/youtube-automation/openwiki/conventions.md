# Conventions — how we work

> Reflects `be342ae`. Canonical: `CLAUDE.md`, `docs/CONSOLIDATION.md`,
> `aividio/pyproject.toml`, `pyproject.toml`.

## Development loop

- **TDD**: failing test first (watch it fail), minimal code to green, refactor.
  Bug fixes start with a reproducing test. Applied this cycle to the shell,
  Fireworks provider, word-count enforcement, video templates, and LLM consumer
  migrations.
- **Two suites, two gates**:
  - Root scripts: `.venv/bin/python -m pytest` — `testpaths = tests/`,
    coverage gate **85%** (`pyproject.toml`).
  - aividio app: `(cd aividio && ../.venv/bin/python -m pytest)` — no coverage
    gate, currently 170+ tests.
- **Lint/type**: `.venv/bin/ruff check aividio/src aividio/tests` (E,F,W; root
  scripts have no ruff config — default rules only).
  `.venv/bin/mypy --config-file aividio/pyproject.toml --python-version 3.12
  aividio/src/aividio/<changed>` — app-wide mypy is env-blocked (missing stubs:
  whisper/ffmpeg/googleapiclient/yaml/jev-ultrafast/feedparser).
- **Render validation**: `ffprobe` on the mp4 — moov atom present, one h264 +
  one aac (+ optional mov_text) stream. Fast iteration = truncated
  `timing.json` (1–2 chapters) → seconds-long render.
- **Live checks**: real Fireworks/Deepgram calls are cheap — the e2e channel
  (`channels/e2e-test/`, 5-min target) runs the whole chain.

## Architecture rules (from `docs/CONSOLIDATION.md`)

- One production system: root scripts are the engine; aividio is the app layer
  and shells out to them — never build a second renderer/orchestrator/DB.
- New modules must improve time-to-video, output quality, reliability, channel
  differentiation, monetization, or distribution measurement.
- Inter-stage contract = the file layout in [architecture.md](architecture.md);
  stages don't import each other (only `format_spec` → `video2pdf` utility).

## Policy guardrails (intentional — don't strip)

Locked per-channel voice + palette, topic dedup via `channels/<slug>/state/`
(`duplicate_topic_block_days`), `guardrails.human_review_required` keeps
publishes `private`, license-safe B-roll only (Pexels/Pixabay/owned).

## Git

- Conventional commits (`feat:`, `fix:`, `test:`, `chore:`, `docs:`, `style:`).
- Commits are **pre-approved** — once work is verified, commit it; never stage
  secrets or unrelated in-flight changes; push/PR only when asked.
- Active branch: `feature/filmfusion-unified-cli`. This wiki lives on
  `docs/openwiki` (isolated worktree runs only; never merge the PR yourself).

## Secrets

`.env` at repo root and `aividio/.env` (both gitignored) — provider keys never
committed. `.env.example` documents the shape; the production CLI normalizes
`AIVIDIO_*` onto the legacy root names (`cli/production.py:_normalized_env`).
