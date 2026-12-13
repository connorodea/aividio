#!/usr/bin/env bash
# Local quality gate. GitHub Actions is disabled for this repo; this is the merge bar.
# Usage: scripts/gate.sh                lint + migrations + full sharded test suite (needs Postgres :55432, Redis :6379)
#        scripts/gate.sh --shards N     run local tests across N parallel shards (overrides VS_GATE_SHARDS)
#        scripts/gate.sh --fast         skip @pytest.mark.slow, @pytest.mark.render, and heavy ffmpeg/chromium/whisper suites
#                                       (cannot be combined with --post-status)
#        scripts/gate.sh --docker       also builds the stack and renders one job end to end
#        scripts/gate.sh --web          also lints, type-checks and builds the Next.js dashboard
#        scripts/gate.sh --remote       runs migrations + tests on Modal (scripts/modal_gate.py); opt-in only
#        scripts/gate.sh --post-status  on success, marks HEAD green on GitHub (status "local-gate"),
#                                       which the main branch ruleset requires before a PR can merge
set -euo pipefail
cd "$(dirname "$0")/.."

want_web=0
want_docker=0
want_remote=0
want_post_status=0
want_fast=0
shards_arg=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --web) want_web=1; shift ;;
    --docker) want_docker=1; shift ;;
    --remote) want_remote=1; shift ;;
    --post-status) want_post_status=1; shift ;;
    --fast) want_fast=1; shift ;;
    --shards)
      [[ $# -ge 2 ]] || { echo "--shards requires a positive integer argument" >&2; exit 2; }
      shards_arg="$2"
      shift 2
      ;;
    --shards=*)
      shards_arg="${1#--shards=}"
      shift
      ;;
    -h|--help)
      sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "unknown flag: $1" >&2
      exit 2
      ;;
  esac
done

if [[ -n "$shards_arg" ]] && ! [[ "$shards_arg" =~ ^[1-9][0-9]*$ ]]; then
  echo "--shards must be a positive integer, got: $shards_arg" >&2
  exit 2
fi

# Posting the required local-gate commit status always demands the full sharded suite.
if [[ "$want_fast" == 1 && "$want_post_status" == 1 ]]; then
  echo "--fast cannot be combined with --post-status (local-gate requires the full suite)" >&2
  exit 1
fi

# Modal is strictly opt-in: VS_GATE_REMOTE defaults to 0 and never auto-escalates under load.
MODAL_VERSION=1.4.3
remote="${VS_GATE_REMOTE:-0}"
[[ "$want_remote" == 1 ]] && remote=1
[[ "$remote" == 1 ]] || remote=0

if [[ "$want_fast" == 1 && "$remote" == 1 ]]; then
  echo "--fast cannot be combined with --remote / VS_GATE_REMOTE=1" >&2
  exit 1
fi

if [[ "$want_post_status" == 1 ]]; then
  # The status names a commit, so the tested tree must be exactly that commit and GitHub must have it.
  [[ -z "$(git status --porcelain)" ]] || { echo "--post-status needs a clean tree" >&2; exit 1; }
  git fetch -q origin
  [[ -n "$(git branch -r --contains HEAD)" ]] || { echo "--post-status needs HEAD pushed first" >&2; exit 1; }
fi

# Optional features (Whisper alignment, YouTube publishing) have tests too: install every extra so a fresh
# checkout runs the same suite as a long-lived one. After syncing once, invoke tools directly from the synced
# venv so subsequent steps never re-contend on the global uv cache lock under heavy parallel load.
uv sync -q --all-extras
venv_bin="${UV_PROJECT_ENVIRONMENT:-.venv}/bin"
run_ruff() { if [[ -x "$venv_bin/ruff" ]]; then "$venv_bin/ruff" "$@"; else uv run --no-sync ruff "$@"; fi; }
run_python() { if [[ -x "$venv_bin/python" ]]; then "$venv_bin/python" "$@"; else uv run --no-sync python "$@"; fi; }
run_alembic() { if [[ -x "$venv_bin/alembic" ]]; then "$venv_bin/alembic" "$@"; else uv run --no-sync alembic "$@"; fi; }

echo "== lint"; run_ruff check src tests migrations scripts
echo "== format"; run_ruff format --check src tests migrations scripts >/dev/null
echo "== licenses"; run_python scripts/license_check.py | tail -1

if [[ "$remote" == 1 ]]; then
  echo "== migrations + tests (modal)"
  modal_args=()
  [[ "$want_post_status" == 1 ]] && modal_args+=(--require-clean)
  [[ -n "$shards_arg" ]] && modal_args+=(--shards "$shards_arg")
  # uvx gets its own small cache: under load the shared uv cache lock is held for hours by other syncs.
  UV_CACHE_DIR="${VS_GATE_UVX_CACHE:-${TMPDIR:-/tmp}/vs-gate-uvx}" MODAL_PROFILE="${MODAL_PROFILE:-connorodea}" \
    uvx -q --from "modal==$MODAL_VERSION" modal run scripts/modal_gate.py ${modal_args[@]+"${modal_args[@]}"}
else
  # Reuse host Postgres (:55432) and host Redis (:6379, or compose Redis :56379) when already listening so
  # the local gate succeeds even when Docker / OrbStack is stopped.
  pg_up=0
  redis_up=0
  redis_port="${VS_GATE_REDIS_PORT:-}"
  nc -z 127.0.0.1 55432 2>/dev/null && pg_up=1
  if [[ -n "$redis_port" ]]; then
    nc -z 127.0.0.1 "$redis_port" 2>/dev/null && redis_up=1
  elif nc -z 127.0.0.1 6379 2>/dev/null; then
    redis_up=1
    redis_port=6379
  elif nc -z 127.0.0.1 56379 2>/dev/null; then
    redis_up=1
    redis_port=56379
  fi

  if [[ "$pg_up" == 1 && "$redis_up" == 1 ]]; then
    echo "== services (reusing postgres :55432 and redis :$redis_port)"
  elif [[ "$pg_up" == 1 ]]; then
    echo "== postgres (reusing :55432); starting redis via docker compose"
    DOCKER_CONTEXT="${DOCKER_CONTEXT:-orbstack}" docker compose up -d --wait redis >/dev/null
    redis_port=56379
  elif [[ "$redis_up" == 1 ]]; then
    echo "== redis (reusing :$redis_port); starting postgres via docker compose"
    DOCKER_CONTEXT="${DOCKER_CONTEXT:-orbstack}" docker compose up -d --wait postgres >/dev/null
  else
    echo "== postgres + redis (docker compose)"
    DOCKER_CONTEXT="${DOCKER_CONTEXT:-orbstack}" docker compose up -d --wait postgres redis >/dev/null
    redis_port=56379
  fi

  # Alembic runs with native .env isolation (VS_ENV_FILE=/dev/null) and scrubbed VS_* keys so a developer's
  # .env (live keys, VS_ENV=production, etc.) can never leak into migration or test runs.
  # Use psycopg from the synced venv rather than requiring a host `psql` binary on PATH.
  mig_db="video_studio_migcheck_$(run_python -c 'import hashlib,os;print(hashlib.sha1(os.getcwd().encode()).hexdigest()[:8])')"
  reset_mig_db() {
    run_python -c '
import sys, psycopg
db, mode = sys.argv[1], sys.argv[2]
with psycopg.connect("postgresql://video:video@localhost:55432/postgres", autocommit=True) as conn:
    conn.execute(f"DROP DATABASE IF EXISTS \"{db}\" WITH (FORCE)")
    if mode == "create":
        conn.execute(f"CREATE DATABASE \"{db}\"")
' "$mig_db" "$1"
  }
  echo "== migrations"
  reset_mig_db create
  (
    for v in $(compgen -e VS_ || true); do
      case "$v" in
        VS_PLAYWRIGHT_MODULE|VS_CHROMIUM_BIN|VS_GATE_*) ;;
        *) unset "$v" ;;
      esac
    done
    export VS_ENV_FILE=/dev/null
    export VS_DATABASE_URL="postgresql+psycopg://video:video@localhost:55432/$mig_db"
    run_alembic upgrade head >/dev/null
    run_alembic check
  )
  reset_mig_db drop >/dev/null 2>&1 || true

  shard_args=(--redis-port "$redis_port")
  [[ -n "$shards_arg" ]] && shard_args+=(--shards "$shards_arg")
  [[ "$want_fast" == 1 ]] && shard_args+=(--fast)
  if [[ "$redis_port" == 56379 && -n "${VS_REDIS_PASSWORD:-}" ]]; then
    shard_args+=(--redis-password "$VS_REDIS_PASSWORD")
  fi
  echo "== tests"
  VS_ENV_FILE=/dev/null run_python scripts/local_sharded_pytest.py "${shard_args[@]}"
fi

if [[ "$want_web" == 1 ]]; then
  echo "== web"; (cd web && pnpm install --frozen-lockfile --silent && pnpm -s lint && pnpm -s typecheck && pnpm -s build >/dev/null)
fi

if [[ "$want_docker" == 1 ]]; then
  echo "== docker e2e"
  export DOCKER_CONTEXT="${DOCKER_CONTEXT:-orbstack}"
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

if [[ "$want_post_status" == 1 ]]; then
  ran="lint format licenses migrations tests"
  [[ "$remote" == 1 ]] && ran+=" (modal)"
  [[ "$want_web" == 1 ]] && ran+=" web"
  [[ "$want_docker" == 1 ]] && ran+=" docker-e2e"
  sha="$(git rev-parse HEAD)"
  repo="$(gh repo view --json nameWithOwner -q .nameWithOwner)"
  env -u GITHUB_TOKEN gh api -X POST "repos/$repo/statuses/$sha" -f state=success -f context=local-gate \
    -f description="$ran on $(hostname -s)" >/dev/null
  echo "posted local-gate=success for $sha"
fi
echo "GATE PASSED"
