#!/usr/bin/env bash
# One-time setup for a fresh clone: git hooks, tools, Python and web dependencies. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")/.."
git config core.hooksPath .githooks
git config blame.ignoreRevsFile .git-blame-ignore-revs
git config pull.ff only
git config fetch.prune true
git config push.autoSetupRemote true
# Worktrees share the primary checkout's .env (gitignored, so a new worktree has none and compose fails).
primary="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")"
if [[ "$primary" != "$PWD" && ! -e .env && -f "$primary/.env" ]]; then ln -s "$primary/.env" .env; echo "linked .env"; fi
for tool in uv pnpm gitleaks gh wt; do
  command -v "$tool" >/dev/null || { echo "missing $tool: brew install ${tool/wt/worktrunk}" >&2; exit 1; }
done
uv sync --all-extras
if [[ "${VS_SKIP_FONT_FETCH:-0}" != "1" ]]; then
  uv run python scripts/fetch_fonts.py
fi
(cd web && pnpm install --frozen-lockfile)
echo "dev setup done; hooks active from .githooks"
