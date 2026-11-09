#!/usr/bin/env bash
# Local quality gate. GitHub Actions is disabled for this repo; this is the merge bar.
# Usage: scripts/gate.sh          lint + full test suite (needs Postgres on :55432)
#        scripts/gate.sh --docker  also builds the stack and renders one job end to end
#        scripts/gate.sh --web     also lints, type-checks and builds the Next.js dashboard
#        scripts/gate.sh --remote  runs migrations + tests on Modal (scripts/modal_gate.py); automatic under load
#        scripts/gate.sh --post-status  on success, marks HEAD green on GitHub (status "local-gate"),
#                                       which the main branch ruleset requires before a PR can merge
set -euo pipefail
cd "$(dirname "$0")/.."
export DOCKER_CONTEXT="${DOCKER_CONTEXT:-orbstack}"

# Optional features (Whisper alignment, YouTube publishing) have tests too: install every extra so a fresh
# checkout runs the same suite as a long-lived one.
uv sync -q --all-extras
if [[ " $* " == *" --post-status "* ]]; then
  # The status names a commit, so the tested tree must be exactly that commit and GitHub must have it.
  [[ -z "$(git status --porcelain)" ]] || { echo "--post-status needs a clean tree" >&2; exit 1; }
  git fetch -q origin
  [[ -n "$(git branch -r --contains HEAD)" ]] || { echo "--post-status needs HEAD pushed first" >&2; exit 1; }
fi

# Migrations and tests run on Modal (scripts/modal_gate.py) with --remote, or by themselves when this machine is
# overloaded (1-minute load above twice the CPU count). VS_GATE_REMOTE=0 forces local, VS_GATE_REMOTE=1 remote.
# The Modal profile is connorodea unless MODAL_PROFILE says otherwise.
MODAL_VERSION=1.4.3
remote="${VS_GATE_REMOTE:-}"
[[ " $* " == *" --remote "* ]] && remote=1
if [[ -z "$remote" ]]; then
  load=$(sysctl -n vm.loadavg 2>/dev/null | awk '{print int($2)}' || true)
  [[ -n "$load" ]] || load=$(awk '{print int($1)}' /proc/loadavg 2>/dev/null || echo 0)
  cpus=$(sysctl -n hw.ncpu 2>/dev/null || nproc)
  if (( ${load:-0} > 2 * ${cpus:-8} )); then remote=1; echo "== load $load on $cpus CPUs: migrations + tests go to Modal"; fi
fi
[[ "$remote" == 1 ]] || remote=0

echo "== lint"; uv run ruff check src tests migrations scripts
echo "== format"; uv run ruff format --check src tests migrations scripts >/dev/null
echo "== licenses"; uv run python scripts/license_check.py | tail -1
if [[ "$remote" == 1 ]]; then
  echo "== migrations + tests (modal)"
  modal_args=()
  [[ " $* " == *" --post-status "* ]] && modal_args+=(--require-clean)
  # uvx gets its own small cache: under load the shared uv cache lock is held for hours by other syncs, and the
  # remote path exists precisely for that situation.
  UV_CACHE_DIR="${VS_GATE_UVX_CACHE:-${TMPDIR:-/tmp}/vs-gate-uvx}" MODAL_PROFILE="${MODAL_PROFILE:-connorodea}" \
    uvx -q --from "modal==$MODAL_VERSION" modal run scripts/modal_gate.py ${modal_args[@]+"${modal_args[@]}"}
else
# A Postgres already answering on :55432 (another worktree's stack, or a host server) is reused: each
# checkout gets its own test database (tests/conftest.py), so parallel gates no longer collide on the port.
if nc -z 127.0.0.1 55432 2>/dev/null; then echo "== postgres (reusing :55432)"; docker compose up -d --wait redis >/dev/null
else echo "== postgres"; docker compose up -d --wait postgres redis >/dev/null; fi
# Alembic needs an explicit database: without one it falls back to config.py's localhost:5432 default. Two
# separate commands, because set -e ignores a failure on the left of && and the gate would carry on.
mig_db="video_studio_migcheck_$(python3 -c 'import hashlib,os;print(hashlib.sha1(os.getcwd().encode()).hexdigest()[:8])')"
export VS_DATABASE_URL="postgresql+psycopg://video:video@localhost:55432/$mig_db"
echo "== migrations"
PGPASSWORD=video psql -h localhost -p 55432 -U video -d postgres -qc "DROP DATABASE IF EXISTS \"$mig_db\"" -c "CREATE DATABASE \"$mig_db\""
uv run alembic upgrade head >/dev/null
uv run alembic check
unset VS_DATABASE_URL
echo "== tests"; uv run pytest -q
fi

if [[ " $* " == *" --web "* ]]; then
  echo "== web"; (cd web && pnpm install --frozen-lockfile --silent && pnpm -s lint && pnpm -s typecheck && pnpm -s build >/dev/null)
fi

if [[ " $* " == *" --docker "* ]]; then
  echo "== docker e2e"
  docker compose up -d --build --wait api worker >/dev/null
  key=$(docker compose exec -T api video-studio create-tenant "gate-$(date +%s)" | python3 -c 'import json,sys;print(json.load(sys.stdin)["api_key"])')
  id=$(curl -fsS -X POST localhost:8080/v1/jobs -H "Authorization: Bearer $key" -H 'Content-Type: application/json' \
       -d '{"topic":"How tides are created by the moon"}' | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')
  for _ in $(seq 1 100); do
    st=$(curl -fsS "localhost:8080/v1/jobs/$id" -H "Authorization: Bearer $key" | python3 -c 'import json,sys;print(json.load(sys.stdin)["status"])')
    [[ "$st" == succeeded || "$st" == failed || "$st" == cancelled ]] && break; sleep 3
  done
  [[ "$st" == succeeded ]] || { echo "docker e2e job ended as $st"; exit 1; }
  url=$(curl -fsS "localhost:8080/v1/jobs/$id/files" -H "Authorization: Bearer $key" | python3 -c 'import json,sys;print(json.load(sys.stdin)["files"]["output.mp4"])')
  tmp=$(mktemp -t vsgate).mp4; curl -fsS -o "$tmp" "$url"
  ffprobe -v error -show_entries stream=codec_name,width,height:format=duration -of compact "$tmp"
  rm -f "$tmp"
fi
if [[ " $* " == *" --post-status "* ]]; then
  ran="lint format licenses migrations tests"
  [[ "$remote" == 1 ]] && ran+=" (modal)"
  [[ " $* " == *" --web "* ]] && ran+=" web"
  [[ " $* " == *" --docker "* ]] && ran+=" docker-e2e"
  sha="$(git rev-parse HEAD)"
  repo="$(gh repo view --json nameWithOwner -q .nameWithOwner)"
  env -u GITHUB_TOKEN gh api -X POST "repos/$repo/statuses/$sha" -f state=success -f context=local-gate \
    -f description="$ran on $(hostname -s)" >/dev/null
  echo "posted local-gate=success for $sha"
fi
echo "GATE PASSED"
