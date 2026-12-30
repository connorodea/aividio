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
previous=''
if [[ -e "$CURRENT_FILE" || -L "$CURRENT_FILE" ]]; then
  previous="$(cat "$CURRENT_FILE")" || { log 'cannot read CURRENT_TAG'; exit 1; }
fi
[[ -z "$previous" || "$previous" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { log 'invalid CURRENT_TAG'; exit 1; }
if [[ -z "$previous" ]]; then
  for record in compose.prod.*.yaml compose.prod.*.yaml.sha256 deployment-history.log images.*.ids schema.* PREVIOUS_TAG PENDING_UPGRADE; do
    if [[ -e "$record" || -L "$record" ]]; then
      log 'CURRENT_TAG is missing or empty on an initialized host; recover the current release tag'; exit 1
    fi
  done
  postgres="$(docker ps -aq --filter 'name=^/video-studio-postgres-1$' &&
    docker ps -aq --filter label=com.docker.compose.project=video-studio --filter label=com.docker.compose.service=postgres &&
    docker volume ls -q --filter 'name=^video-studio_pg_data$' &&
    docker volume ls -q --filter label=com.docker.compose.project=video-studio --filter label=com.docker.compose.volume=pg_data)" ||
    { log 'cannot check PostgreSQL state with missing or empty CURRENT_TAG'; exit 1; }
  [[ -z "$postgres" ]] || { log 'CURRENT_TAG is missing or empty with existing PostgreSQL data; recover the current release tag'; exit 1; }
fi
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
check_running_mounts() {
  local version="$1" mounts service target expected actual format
  mounts="$(VS_IMAGE_TAG="$version" docker compose -f "compose.prod.$version.yaml" config --format json | python3 -c '
import json, sys
config = json.load(sys.stdin)
services = config["services"]
targets = {"postgres": "/var/lib/postgresql/data", "api": "/data", "worker": "/data"}
if "worker-fast" in services:
    targets["worker-fast"] = "/data"
for service, target in targets.items():
    mount, = (m for m in services[service]["volumes"] if m["target"] == target)
    kind, source = mount["type"], mount["source"]
    if kind == "volume":
        source = config["volumes"][source]["name"]
    elif kind != "bind":
        sys.exit("expected a persistent mount")
    writable = "false" if mount.get("read_only") else "true"
    print(f"{service}\t{target}\t{kind}:{source}:{writable}")
')" || { log 'cannot verify media and database mounts in saved compose'; return 1; }
  while IFS=$'\t' read -r service target expected; do
    format="{{if .State.Running}}{{range .Mounts}}{{if eq .Destination \"$target\"}}{{.Type}}:{{if eq .Type \"volume\"}}{{.Name}}{{else}}{{.Source}}{{end}}:{{.RW}}{{end}}{{end}}{{end}}"
    actual="$(docker inspect --format "$format" "video-studio-$service-1")" || actual=''
    [[ "$actual" == "$expected" ]] || { log "running $service mount at $target differs from saved compose"; return 1; }
  done <<< "$mounts"
}
record_attempt() {
  python3 -c '
import json, sys
previous, target, before, after, status = sys.argv[1:]
if status != "0" and after == before:
    # A failed retry on a restored backup does not invalidate a previously observed migration.
    with open("PENDING_UPGRADE") as pending:
        after = json.load(pending)["after"] or after
print(json.dumps(dict(previous=previous, target=target, before=before, after=after)))
' "$previous" "$TAG" "$prior_schema" "$1" "${2:-0}" > PENDING_UPGRADE.next
  mv PENDING_UPGRADE.next PENDING_UPGRADE
}
check_attempt() {
  python3 -c '
import json, sys
attempt = json.load(sys.stdin)
previous, target, retained, live = sys.argv[1:]
same_attempt = attempt["target"] == target and attempt["previous"] == previous and attempt["before"] == retained
# CURRENT_TAG may already have been promoted when final bookkeeping was interrupted.
promoted = previous == target == attempt["target"] and live == retained == attempt["after"]
sys.exit(0 if promoted or (same_attempt and live in (retained, attempt["after"])) else 1)
' "$previous" "$TAG" "$prior_schema" "$live" < PENDING_UPGRADE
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
  for record in deployment-history.log compose.prod.*.yaml.sha256 images.*.ids schema.* PENDING_UPGRADE; do
    if [[ -e "$record" || -L "$record" ]]; then legacy=0; break; fi
  done
  if (( legacy )); then
    snapshot="compose.prod.$previous.yaml"
    [[ -f "$snapshot" && ! -L "$snapshot" ]] || { log "missing saved compose file for $previous"; exit 1; }
    digest="$(compose_digest "$snapshot")"
    live="$(docker exec video-studio-postgres-1 "${schema_query[@]}")"
    [[ -n "$live" ]] || { log 'cannot determine current database schema'; exit 1; }
    check_running_mounts "$previous" || exit 1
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
pending=0
if [[ -e PENDING_UPGRADE || -L PENDING_UPGRADE ]]; then pending=1; fi
check_images "$TAG" "$((ROLLBACK || pending))" || exit 1
if (( ROLLBACK )); then
  [[ -n "$previous" && -f "compose.prod.$TAG.yaml" && -s "schema.$TAG" ]] || { log 'rollback version is not retained'; exit 1; }
  check_retained_compose "$TAG" || exit 1
  live="$(schema "$previous")"
  [[ -n "$live" && "$live" == "$(cat "schema.$TAG")" ]] || { log 'rollback blocked: database schema differs; restore a verified backup to a separate database'; exit 1; }
else
  [[ "$TAG" == "$previous" || ! -f "schema.$TAG" || "$pending" == 1 ]] || { log 'retained versions require --rollback'; exit 1; }
  if (( pending )); then check_retained_compose "$TAG" || exit 1; fi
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
migrated_schema=''
if [[ -n "$previous" ]]; then
  prior_schema="$(cat "schema.$previous")"
  live="$(schema "$previous")"
  [[ -n "$live" ]] || { log 'cannot determine current database schema'; exit 1; }
  if (( pending && ! ROLLBACK )); then
    if ! check_attempt; then
      log 'pending upgrade target or database schema drift; review before deployment'; exit 1
    fi
    if [[ "$previous" == "$TAG" ]]; then
      # The marker moved after the health check. Finish the journal without losing PREVIOUS_TAG.
      healthy "$TAG" || { log 'pending activation is unhealthy'; exit 1; }
      old_tag="$(cat PREVIOUS_TAG)"
      last="$(tail -n 1 deployment-history.log)"
      if [[ "${last#* }" != "$old_tag $TAG" ]]; then
        printf '%s %s %s\n' "$(date -u +%FT%TZ)" "$old_tag" "$TAG" >> deployment-history.log
      fi
      unlink PENDING_UPGRADE
      log "activated $TAG"; exit 0
    fi
  elif [[ "$live" != "$prior_schema" ]]; then
    log 'database schema drift; review before deployment'; exit 1
  fi
  if [[ "$TAG" != "$previous" ]]; then
    [[ -x "$APP_DIR/vs-backup.sh" ]] || { log 'a verified backup script is required before changing versions'; exit 1; }
    "$APP_DIR/vs-backup.sh"
    if (( ! ROLLBACK && ! pending )); then record_attempt ''; pending=1; fi
  fi
fi
log "activating $TAG (previous: ${previous:-none})"
if (( ! ROLLBACK )); then
  compose "$TAG" up -d postgres redis
  migration_status=0
  compose "$TAG" --profile migrate run --rm migrate || migration_status=$?
  if (( pending )) && [[ "$previous" != "$TAG" ]]; then
    # Even a failed command may have committed migrations. Observe it before attempting app startup.
    migrated_schema="$(schema "$TAG")"
    [[ -n "$migrated_schema" ]] || { log 'cannot record post-migration database schema'; exit 1; }
    record_attempt "$migrated_schema" "$migration_status"
  fi
  (( migration_status == 0 )) || { log "migration failed for $TAG"; exit "$migration_status"; }
fi
# Database downgrades are never automatic. Existing data and credentials stay in place.
# shellcheck disable=SC2046
if ! compose "$TAG" up -d --remove-orphans $services; then
  failure='startup failed'
elif ! healthy "$TAG"; then
  failure='health check failed'
else
  current_schema="$(schema "$TAG")"
  [[ -n "$current_schema" ]] || { log 'cannot record deployed database schema'; exit 1; }
  [[ -z "$migrated_schema" || "$current_schema" == "$migrated_schema" ]] || { log 'database schema drift after migration'; exit 1; }
  printf '%s\n' "$current_schema" > "schema.$TAG"
  printf '%s\n' "$previous" > PREVIOUS_TAG
  printf '%s\n' "$TAG" > CURRENT_TAG.next
  mv CURRENT_TAG.next "$CURRENT_FILE"
  printf '%s %s %s\n' "$(date -u +%FT%TZ)" "${previous:-none}" "$TAG" >> deployment-history.log
  # A rollback only gets here with a matching schema, so it also ends the failed attempt.
  if (( pending )); then unlink PENDING_UPGRADE; fi
  log "activated $TAG"
  exit 0
fi
log "$failure for $TAG"
if [[ -n "$previous" && "$previous" != "$TAG" ]]; then
  live="$(schema "$TAG")"
  if [[ -n "$live" && "$live" == "$prior_schema" ]]; then
    check_retained_compose "$previous" || { log 'automatic rollback blocked: cannot verify compose snapshot'; exit 1; }
    check_images "$previous" 1 || { log 'automatic rollback blocked: retained image identities do not match'; exit 1; }
    log "rolling back to $previous"
    # shellcheck disable=SC2046
    rollback_services="$(app_services_for "$previous")" || { log 'invalid rollback compose'; exit 1; }
    if compose "$previous" up -d --remove-orphans $rollback_services && healthy "$previous"; then
      # The database never changed, so the attempt is over and must not block the next release.
      if (( pending && ! ROLLBACK )); then unlink PENDING_UPGRADE; fi
      log "rolled back to $previous"
    else
      log "rollback to $previous is unhealthy; inspect service logs"
    fi
  else
    log 'automatic rollback blocked: schema changed; restore the backup to a separate database and reconcile later writes before switching (deploy/server/README.md)'
  fi
fi
exit 1
