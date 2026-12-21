#!/usr/bin/env bash
# Activate an already-loaded version. Use --rollback TAG for a retained version with the same database schema.
# /opt/video-studio/vs-deploy.sh X.Y.Z | /opt/video-studio/vs-deploy.sh --rollback X.Y.Z
# This file is prepared locally; running it on production requires the owner's reviewed deployment approval.
set -euo pipefail
APP_DIR="${VS_DEPLOY_APP_DIR:-/opt/video-studio}"
ROLLBACK=0
if [[ "${1:-}" == --rollback ]]; then ROLLBACK=1; shift; fi
TAG="${1:?usage: vs-deploy.sh [--rollback] X.Y.Z}"
[[ $# == 1 && "$TAG" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || { echo 'invalid release version' >&2; exit 2; }
CURRENT_FILE="$APP_DIR/CURRENT_TAG"
HEALTH_TIMEOUT_S="${VS_DEPLOY_HEALTH_TIMEOUT_S:-180}"
cd "$APP_DIR"
exec 9>"$APP_DIR/.deploy.lock"
flock -n 9 || { echo 'another deploy is running' >&2; exit 1; }
log() { echo "$(date -u +%FT%TZ) $*"; }
previous="$(cat "$CURRENT_FILE" 2>/dev/null || true)"
[[ -z "$previous" || "$previous" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { log 'invalid CURRENT_TAG'; exit 1; }
compose_for() {
  if [[ -f "compose.prod.$1.yaml" ]]; then printf '%s\n' "compose.prod.$1.yaml"; else printf '%s\n' compose.prod.yaml; fi
}
compose() { VS_IMAGE_TAG="$1" docker compose -f "$(compose_for "$1")" "${@:2}"; }
schema() {
  compose "$1" exec -T postgres psql -U video -d video_studio -At -c 'SELECT version_num FROM alembic_version ORDER BY version_num'
}
app_services_for() {
  if compose "$1" config --services | grep -qx worker-fast; then echo 'api worker worker-fast web'; else echo 'api worker web'; fi
}
healthy() {
  local target="$1" deadline=$((SECONDS + HEALTH_TIMEOUT_S)) state svc
  while (( SECONDS < deadline )); do
    if curl -fsS -o /dev/null http://127.0.0.1:8080/ready && curl -fsS -o /dev/null http://127.0.0.1:3100/login \
      && [[ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:3100/)" == 307 ]]; then
      local good=1
      for svc in $(app_services_for "$target"); do
        [[ "$svc" == worker* ]] || continue
        state="$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' "video-studio-$svc-1")" || state=''
        [[ "$state" == 'true 0' ]] || good=0
      done
      [[ "$good" == 0 ]] || return 0
    fi
    sleep 3
  done
  return 1
}
# Retain immutable image identities and compose snapshots. Never prune rollback images here.
ids=''
for image in "video-studio-api:$TAG" "video-studio-web:$TAG"; do
  id="$(docker image inspect --format '{{.Id}}' "$image")" || { log "image $image is not loaded"; exit 1; }
  ids+="$id"$'\n'
done
if [[ -f "images.$TAG.ids" ]]; then
  [[ "$(cat "images.$TAG.ids")" == "${ids%$'\n'}" ]] || { log 'versioned image was replaced'; exit 1; }
else
  printf '%s' "$ids" > "images.$TAG.ids"
fi
if (( ROLLBACK )); then
  [[ -n "$previous" && -f "compose.prod.$TAG.yaml" && -s "schema.$TAG" ]] || { log 'rollback version is not retained'; exit 1; }
  live="$(schema "$previous")"
  [[ -n "$live" && "$live" == "$(cat "schema.$TAG")" ]] || { log 'rollback blocked: database schema differs; restore a verified backup to a separate database'; exit 1; }
else
  [[ "$TAG" == "$previous" || ! -f "schema.$TAG" ]] || { log 'retained versions require --rollback'; exit 1; }
  if [[ -f "compose.prod.$TAG.yaml" ]]; then
    cmp -s compose.prod.yaml "compose.prod.$TAG.yaml" || { log 'versioned compose file was replaced'; exit 1; }
  else
    cp compose.prod.yaml "compose.prod.$TAG.yaml"
  fi
fi
prior_schema=''
if [[ -n "$previous" ]]; then
  prior_schema="$(schema "$previous")"
  [[ -n "$prior_schema" ]] || { log 'cannot determine current database schema'; exit 1; }
  if [[ -f "schema.$previous" ]]; then
    [[ "$prior_schema" == "$(cat "schema.$previous")" ]] || { log 'database schema drift; review before deployment'; exit 1; }
  else
    printf '%s\n' "$prior_schema" > "schema.$previous"
  fi
  if [[ "$TAG" != "$previous" ]]; then
    [[ -x "$APP_DIR/vs-backup.sh" ]] || { log 'a verified backup script is required before changing versions'; exit 1; }
    "$APP_DIR/vs-backup.sh"
  fi
fi
log "activating $TAG (previous: ${previous:-none})"
if (( ! ROLLBACK )); then
  compose "$TAG" up -d postgres redis
  compose "$TAG" --profile migrate run --rm migrate
fi
# Database downgrades are never automatic. Existing data and credentials stay in place.
# shellcheck disable=SC2046
if compose "$TAG" up -d --remove-orphans $(app_services_for "$TAG") && healthy "$TAG"; then
  current_schema="$(schema "$TAG")"
  [[ -n "$current_schema" ]] || { log 'cannot record deployed database schema'; exit 1; }
  printf '%s\n' "$current_schema" > "schema.$TAG"
  printf '%s\n' "$previous" > PREVIOUS_TAG
  printf '%s\n' "$TAG" > CURRENT_TAG.next
  mv CURRENT_TAG.next "$CURRENT_FILE"
  printf '%s %s %s\n' "$(date -u +%FT%TZ)" "${previous:-none}" "$TAG" >> deployment-history.log
  log "activated $TAG"
  exit 0
fi
log "health check failed for $TAG"
if [[ -n "$previous" && "$previous" != "$TAG" ]]; then
  live="$(schema "$TAG")"
  if [[ -n "$live" && "$live" == "$prior_schema" ]]; then
    log "rolling back to $previous"
    # shellcheck disable=SC2046
    if compose "$previous" up -d --remove-orphans $(app_services_for "$previous") && healthy "$previous"; then
      log "rolled back to $previous"
    else
      log "rollback to $previous is unhealthy; inspect service logs"
    fi
  else
    log 'automatic rollback blocked: schema changed; keep backups and use the documented restore procedure'
  fi
fi
exit 1
