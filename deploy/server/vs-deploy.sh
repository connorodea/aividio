#!/usr/bin/env bash
# Switch the running stack to an already-loaded image tag, with a health check and automatic rollback.
#   /opt/video-studio/vs-deploy.sh <tag>
# Run by scripts/release.sh over SSH after it loads video-studio-{api,web}:<tag>. Safe to re-run.
set -euo pipefail

APP_DIR=/opt/video-studio
TAG="${1:?usage: vs-deploy.sh <tag>}"
CURRENT_FILE="$APP_DIR/CURRENT_TAG"
HEALTH_TIMEOUT_S=180

cd "$APP_DIR"
exec 9>"$APP_DIR/.deploy.lock"
flock -n 9 || { echo "another deploy is running" >&2; exit 1; }

log() { echo "$(date -u +%FT%TZ) $*"; }

for image in "video-studio-api:$TAG" "video-studio-web:$TAG"; do
  docker image inspect "$image" >/dev/null 2>&1 || { log "image $image is not loaded"; exit 1; }
done

previous="$(cat "$CURRENT_FILE" 2>/dev/null || true)"

worker_ok() {
  local target="$1" state svc
  local containers=(video-studio-worker-1)
  if compose "$target" config --services 2>/dev/null | grep -qx worker-fast; then
    containers+=(video-studio-worker-fast-1)
  fi
  for svc in "${containers[@]}"; do
    state="$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' "$svc" 2>/dev/null)" || return 1
    [[ "$state" == "true 0" ]] || return 1
  done
}

healthy() {
  local target="$1"
  local deadline=$((SECONDS + HEALTH_TIMEOUT_S))
  while (( SECONDS < deadline )); do
    # /login is prerendered and never runs the proxy; / must redirect a logged-out visitor (307), not 500.
    if curl -fsS -o /dev/null http://127.0.0.1:8080/ready && curl -fsS -o /dev/null http://127.0.0.1:3100/login \
      && [[ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:3100/)" == 307 ]] && worker_ok "$target"; then
      return 0
    fi
    sleep 3
  done
  return 1
}

log "deploying $TAG (previous: ${previous:-none})"
# Each release keeps its own compose file, so a rollback runs the previous release with the file it shipped with.
cp compose.prod.yaml "compose.prod.$TAG.yaml"
compose_for() { local f="compose.prod.$1.yaml"; [[ -f "$f" ]] && echo "$f" || echo compose.prod.yaml; }
compose() { VS_IMAGE_TAG="$1" docker compose -f "$(compose_for "$1")" "${@:2}"; }
# Migrations run forward only; a rollback keeps the newer schema, so migrations must stay backward compatible.
compose "$TAG" up -d postgres redis
# A verified dump right before migrating bounds data loss from a bad migration to zero (RPO 0 for the schema step).
if [[ -n "$previous" && -x "$APP_DIR/vs-backup.sh" ]]; then
  log "pre-migration backup"
  "$APP_DIR/vs-backup.sh"
fi
app_services_for() {
  local target="$1"
  if compose "$target" config --services 2>/dev/null | grep -qx worker-fast; then
    echo "api worker worker-fast web"
  else
    echo "api worker web"
  fi
}

compose "$TAG" --profile migrate run --rm migrate
# shellcheck disable=SC2046
compose "$TAG" up -d --remove-orphans $(app_services_for "$TAG")

if healthy "$TAG"; then
  echo "$TAG" > "$CURRENT_FILE"
  log "deployed $TAG"
  exit 0
fi

log "health check failed for $TAG"
if [[ -n "$previous" && "$previous" != "$TAG" ]]; then
  log "rolling back to $previous"
  # shellcheck disable=SC2046
  compose "$previous" up -d --remove-orphans $(app_services_for "$previous")
  if healthy "$previous"; then
    log "rolled back to $previous"
  else
    log "rollback to $previous is unhealthy too; check: docker compose -f compose.prod.yaml logs"
  fi
fi
exit 1
