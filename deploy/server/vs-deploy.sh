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
[[ "$HEALTH_TIMEOUT_S" =~ ^[1-9][0-9]*$ ]] || { echo 'health timeout must be a positive integer' >&2; exit 2; }
cd "$APP_DIR"
exec 9>"$APP_DIR/.deploy.lock"
flock -n 9 || { echo 'another deploy is running' >&2; exit 1; }
log() { echo "$(date -u +%FT%TZ) $*"; }
previous="$(cat "$CURRENT_FILE" 2>/dev/null || true)"
[[ -z "$previous" || "$previous" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { log 'invalid CURRENT_TAG'; exit 1; }
compose() {
  # A snapshot can change after preflight. Never fall back to an unversioned file.
  check_retained_compose "$1" >&2 || return 1
  VS_IMAGE_TAG="$1" docker compose -f "compose.prod.$1.yaml" "${@:2}"
}
schema_query=(psql -U video -d video_studio -At -c 'SELECT version_num FROM alembic_version ORDER BY version_num')
schema() { compose "$1" exec -T postgres "${schema_query[@]}"; }
app_services_for() {
  local available
  available="$(compose "$1" config --services)" || return 1
  for required in api worker web; do
    grep -qx "$required" <<< "$available" || return 1
  done
  if grep -qx worker-fast <<< "$available"; then echo 'api worker worker-fast web'; else echo 'api worker web'; fi
}
health_request() {
  local deadline="$1" remaining
  shift
  remaining=$((deadline - SECONDS))
  (( remaining > 0 )) || remaining=1
  curl --connect-timeout "$remaining" --max-time "$remaining" "$@"
}
healthy() {
  local target="$1" deadline state svc services
  services="$(app_services_for "$target")" || return 1
  deadline=$((SECONDS + HEALTH_TIMEOUT_S))
  while :; do
    if health_request "$deadline" -fsS -o /dev/null http://127.0.0.1:8080/ready \
      && health_request "$deadline" -fsS -o /dev/null http://127.0.0.1:3100/login \
      && [[ "$(health_request "$deadline" -s -o /dev/null -w '%{http_code}' http://127.0.0.1:3100/)" == 307 ]]; then
      local good=1
      for svc in $services; do
        [[ "$svc" == worker* ]] || continue
        state="$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' "video-studio-$svc-1")" || state=''
        [[ "$state" == 'true 0' ]] || good=0
      done
      [[ "$good" == 0 ]] || return 0
    fi
    (( SECONDS < deadline )) || return 1
    sleep 3
  done
  return 1
}
# Retain immutable image identities and compose snapshots. Never prune rollback images here.
check_images() {
  local target="$1" retained="$2" attest_running="${3:-0}" ids='' id image svc state
  if [[ "$retained" == 1 && ! -s "images.$target.ids" ]]; then
    log "image identities for $target are not retained"; return 1
  fi
  for svc in api web; do
    image="video-studio-$svc:$target"
    id="$(docker image inspect --format '{{.Id}}' "$image")" || { log "image $image is not loaded"; return 1; }
    [[ -n "$id" ]] || { log "missing image identity for $image"; return 1; }
    if (( attest_running )); then
      state="$(docker inspect --format '{{.State.Running}} {{.Image}}' "video-studio-$svc-1")" || state=''
      [[ "$state" == "true $id" ]] || { log "running image for $svc does not match $image"; return 1; }
    fi
    ids+="$id"$'\n'
  done
  if [[ -f "images.$target.ids" ]]; then
    [[ "$(cat "images.$target.ids")" == "${ids%$'\n'}" ]] || { log "versioned image for $target was replaced"; return 1; }
  else
    printf '%s' "$ids" > "images.$target.ids"
  fi
}
compose_digest() {
  local sum
  if command -v sha256sum >/dev/null 2>&1; then
    sum="$(sha256sum < "$1")" || return 1
  else
    sum="$(shasum -a 256 < "$1")" || return 1
  fi
  [[ "${sum%% *}" =~ ^[0-9a-f]{64}$ ]] || return 1
  printf '%s\n' "${sum%% *}"
}
check_retained_compose() {
  local file="compose.prod.$1.yaml" actual
  [[ -f "$file" && -f "$file.sha256" && -s "$file.sha256" ]] || { log "compose file or checksum for $1 is not retained"; return 1; }
  actual="$(compose_digest "$file")" || { log "cannot read compose file for $1"; return 1; }
  [[ "$actual" == "$(cat "$file.sha256")" ]] || { log "versioned compose file was replaced for $1"; return 1; }
}
if (( ! ROLLBACK )) && [[ -n "$previous" && "$TAG" != "$previous" ]]; then
  IFS=. read -r major minor patch <<< "$TAG"
  IFS=. read -r old_major old_minor old_patch <<< "$previous"
  if (( 10#$major < 10#$old_major ||
        (10#$major == 10#$old_major && 10#$minor < 10#$old_minor) ||
        (10#$major == 10#$old_major && 10#$minor == 10#$old_minor && 10#$patch < 10#$old_patch) )); then
    log 'downgrades require --rollback and a retained compatible version'; exit 1
  fi
  # A pre-records installation has no history or retention metadata. Even an empty record rules it out.
  legacy=1
  for record in deployment-history.log compose.prod.*.yaml.sha256 images.*.ids schema.*; do
    if [[ -e "$record" || -L "$record" ]]; then legacy=0; break; fi
  done
  if (( legacy )); then
    snapshot="compose.prod.$previous.yaml"
    [[ -f "$snapshot" && ! -L "$snapshot" ]] || { log "missing saved compose file for $previous"; exit 1; }
    digest="$(compose_digest "$snapshot")"
    live="$(docker exec video-studio-postgres-1 "${schema_query[@]}")"
    [[ -n "$live" ]] || { log 'cannot determine current database schema'; exit 1; }
    check_images "$previous" 0 1 || exit 1
    printf '%s\n' "$digest" > "$snapshot.sha256"
    printf '%s\n' "$live" > "schema.$previous"
    log "adopted $previous from the saved compose file and running images" | tee -a deployment-history.log
  fi
fi
if [[ -n "$previous" ]]; then
  check_retained_compose "$previous" || exit 1
  check_images "$previous" 1 || exit 1
  [[ -s "schema.$previous" ]] || { log "database schema for $previous is not retained"; exit 1; }
  [[ -f deployment-history.log && -s deployment-history.log ]] || { log 'deployment history is not retained'; exit 1; }
fi
check_images "$TAG" "$ROLLBACK" || exit 1
if (( ROLLBACK )); then
  [[ -n "$previous" && -f "compose.prod.$TAG.yaml" && -s "schema.$TAG" ]] || { log 'rollback version is not retained'; exit 1; }
  check_retained_compose "$TAG" || exit 1
  live="$(schema "$previous")"
  [[ -n "$live" && "$live" == "$(cat "schema.$TAG")" ]] || { log 'rollback blocked: database schema differs; restore a verified backup to a separate database'; exit 1; }
else
  [[ "$TAG" == "$previous" || ! -f "schema.$TAG" ]] || { log 'retained versions require --rollback'; exit 1; }
  if [[ -f "compose.prod.$TAG.yaml" ]]; then
    cmp -s compose.prod.yaml "compose.prod.$TAG.yaml" || { log 'versioned compose file was replaced'; exit 1; }
    check_retained_compose "$TAG" || exit 1
  else
    [[ ! -e "compose.prod.$TAG.yaml.sha256" ]] || { log 'retained compose file is missing'; exit 1; }
    cp compose.prod.yaml "compose.prod.$TAG.yaml"
    compose_digest "compose.prod.$TAG.yaml" > "compose.prod.$TAG.yaml.sha256"
  fi
fi
services="$(app_services_for "$TAG")" || { log 'invalid compose services; need api, worker and web'; exit 1; }
prior_schema=''
if [[ -n "$previous" ]]; then
  prior_schema="$(schema "$previous")"
  [[ -n "$prior_schema" ]] || { log 'cannot determine current database schema'; exit 1; }
  [[ "$prior_schema" == "$(cat "schema.$previous")" ]] || { log 'database schema drift; review before deployment'; exit 1; }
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
if compose "$TAG" up -d --remove-orphans $services && healthy "$TAG"; then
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
    check_retained_compose "$previous" || { log 'automatic rollback blocked: cannot verify compose snapshot'; exit 1; }
    check_images "$previous" 1 || { log 'automatic rollback blocked: retained image identities do not match'; exit 1; }
    log "rolling back to $previous"
    # shellcheck disable=SC2046
    rollback_services="$(app_services_for "$previous")" || { log 'invalid rollback compose'; exit 1; }
    if compose "$previous" up -d --remove-orphans $rollback_services && healthy "$previous"; then
      log "rolled back to $previous"
    else
      log "rollback to $previous is unhealthy; inspect service logs"
    fi
  else
    log 'automatic rollback blocked: schema changed; restore the backup to a separate database and reconcile later writes before switching (deploy/server/README.md)'
  fi
fi
exit 1
