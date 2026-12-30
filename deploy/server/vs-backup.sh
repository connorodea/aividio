#!/usr/bin/env bash
# Nightly logical backup of the Video Studio database, verified by restoring it into a throwaway Postgres.
#   /opt/video-studio/vs-backup.sh            (run by vs-backup.timer)
# Writes a uniquely named video_studio-<UTC timestamp>-*.dump (pg_dump custom format) plus a .sha256 file.
# Nothing is deleted automatically; the disk alert (HostDiskSpaceLow) warns before space runs out.
# Whole-server copies come from Hetzner's daily backups (hcloud server enable-backup).
set -euo pipefail

APP_DIR=/opt/video-studio
DEST=/var/backups/video-studio
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

log() { echo "$(date -u +%FT%TZ) $*"; }

cd "$APP_DIR"
mkdir -p "$DEST" && chmod 700 "$DEST"
tag="$(cat "$APP_DIR/CURRENT_TAG")"
compose() { VS_IMAGE_TAG="$tag" docker compose -f compose.prod.yaml "$@"; }

part="$(mktemp "$DEST/video_studio-$STAMP-XXXXXXXX")"
OUT="$part.dump"
VERIFY_NAME="vs-backup-verify-${part##*/video_studio-}"
# Only the unfinished working file and the disposable database are removed, never a published dump.
cleanup() { rm -f "$part"; docker rm -f "$VERIFY_NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT
compose exec -T postgres pg_dump -U video -d video_studio -Fc --no-owner > "$part"
# Publish a complete mode-600 dump without replacing even a pre-existing final name.
ln "$part" "$OUT"
unlink "$part"
sha256sum "$OUT" > "$OUT.sha256"

# Prove the dump restores: load it into a disposable Postgres and compare table counts with production.
docker run -d --name "$VERIFY_NAME" -e POSTGRES_PASSWORD=verify -e POSTGRES_DB=verify postgres:17-alpine >/dev/null
for _ in $(seq 1 60); do
  docker exec "$VERIFY_NAME" pg_isready -U postgres -d verify >/dev/null 2>&1 && break
  sleep 1
done
docker exec -i "$VERIFY_NAME" pg_restore -U postgres -d verify --no-owner < "$OUT"

tables_sql="select count(*) from pg_stat_user_tables"
# Rows can be added while the dump runs, so a restored count may trail the live one but never exceed it.
exact_sql="select (select count(*) from tenants) || ' ' || (select count(*) from jobs) || ' ' || (select count(*) from api_keys)"
read -r -a live <<<"$(compose exec -T postgres psql -U video -d video_studio -At -c "$exact_sql")"
read -r -a restored <<<"$(docker exec "$VERIFY_NAME" psql -U postgres -d verify -At -c "$exact_sql")"
tables="$(docker exec "$VERIFY_NAME" psql -U postgres -d verify -At -c "$tables_sql")"

for i in 0 1 2; do
  if [[ -z "${restored[$i]:-}" ]] || (( restored[i] > live[i] )); then
    log "VERIFY FAILED: live tenants/jobs/api_keys=${live[*]} restored=${restored[*]:-none} ($OUT)"
    exit 1
  fi
done
log "backup ok: $OUT ($(du -h "$OUT" | cut -f1), $tables tables, restored tenants/jobs/api_keys=${restored[*]})"

# Exposed by node-exporter's textfile collector; the BackupStale alert fires when this stops advancing.
TEXTFILE_DIR=/var/lib/node_exporter/textfile
mkdir -p "$TEXTFILE_DIR"
printf '# HELP vs_backup_last_success_timestamp_seconds Unix time of the last verified database backup.\n# TYPE vs_backup_last_success_timestamp_seconds gauge\nvs_backup_last_success_timestamp_seconds %s\n' \
  "$(date -u +%s)" > "$TEXTFILE_DIR/vs_backup.prom.tmp"
mv "$TEXTFILE_DIR/vs_backup.prom.tmp" "$TEXTFILE_DIR/vs_backup.prom"
