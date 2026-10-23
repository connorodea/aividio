#!/usr/bin/env bash
# Local quality gate. GitHub Actions is disabled for this repo; this is the merge bar.
# Usage: scripts/gate.sh          lint + full test suite (needs Postgres on :55432)
#        scripts/gate.sh --docker  also builds the stack and renders one job end to end
#        scripts/gate.sh --web     also type-checks and builds the Next.js dashboard
set -euo pipefail
cd "$(dirname "$0")/.."
export DOCKER_CONTEXT="${DOCKER_CONTEXT:-orbstack}"

# Optional features (Whisper alignment, YouTube publishing) have tests too: install every extra so a fresh
# checkout runs the same suite as a long-lived one.
uv sync -q --all-extras
echo "== lint"; uv run ruff check src tests migrations scripts
echo "== licenses"; uv run python scripts/license_check.py | tail -1
echo "== postgres"; docker compose up -d --wait postgres redis >/dev/null
echo "== migrations"; uv run alembic upgrade head >/dev/null && uv run alembic check
echo "== tests"; uv run pytest -q

if [[ " $* " == *" --web "* ]]; then
  echo "== web"; (cd web && pnpm install --frozen-lockfile --silent && pnpm -s typecheck && pnpm -s build >/dev/null)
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
echo "GATE PASSED"
