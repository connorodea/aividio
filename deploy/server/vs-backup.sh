#!/usr/bin/env bash
# Nightly logical backup of the Video Studio database (and optional media volume),
# verified by restoring the DB dump into a disposable Postgres container before
# optional encryption, off-site replication, retention pruning, and metric advancement.
#   /opt/video-studio/vs-backup.sh            (run by vs-backup.timer and vs-deploy.sh)
set -euo pipefail
umask 077

APP_DIR="${VS_BACKUP_APP_DIR:-/opt/video-studio}"
DEST="${VS_BACKUP_DEST:-/var/backups/video-studio}"
TEXTFILE_DIR="${VS_BACKUP_TEXTFILE_DIR:-/var/lib/node_exporter/textfile}"
STAMP="${VS_BACKUP_STAMP:-$(date -u +%Y%m%dT%H%M%SZ)}"
RETENTION_DAYS="${VS_BACKUP_RETENTION_DAYS:-14}"
MEDIA_DIR="${VS_BACKUP_MEDIA_DIR:-}"
INCLUDE_MEDIA="${VS_BACKUP_INCLUDE_MEDIA:-false}"
PASSPHRASE_FILE="${VS_BACKUP_PASSPHRASE_FILE:-}"
AGE_RECIPIENT="${VS_BACKUP_AGE_RECIPIENT:-}"
OFFSITE_URI="${VS_BACKUP_OFFSITE_URI:-${VS_BACKUP_S3_URI:-}}"
OFFSITE_TOOL="${VS_BACKUP_OFFSITE_TOOL:-auto}"
S3_ENDPOINT_URL="${VS_BACKUP_S3_ENDPOINT_URL:-}"

OUT="$DEST/video_studio-$STAMP.dump"
MEDIA_OUT="$DEST/video_studio-media-$STAMP.tar.gz"
MANIFEST="$DEST/video_studio-manifest-$STAMP.json"
VERIFY_NAME="vs-backup-verify-$STAMP"
VERIFY_STARTED=0
ENCRYPT_MODE="none"

log() { echo "$(date -u +%FT%TZ) $*"; }
die() { log "ERROR: $*" >&2; exit 1; }

# --- Upfront configuration validation (before creating or writing any artifacts) ---
if [[ ! "$RETENTION_DAYS" =~ ^[0-9]+$ ]]; then
  die "VS_BACKUP_RETENTION_DAYS must be a non-negative integer (got '$RETENTION_DAYS')"
fi

if [[ -n "$PASSPHRASE_FILE" && -n "$AGE_RECIPIENT" ]]; then
  die "Set at most one of VS_BACKUP_PASSPHRASE_FILE or VS_BACKUP_AGE_RECIPIENT, not both"
fi

if [[ -n "$PASSPHRASE_FILE" ]]; then
  [[ -f "$PASSPHRASE_FILE" && -s "$PASSPHRASE_FILE" ]] || die "VS_BACKUP_PASSPHRASE_FILE is missing or empty: $PASSPHRASE_FILE"
  command -v openssl >/dev/null 2>&1 || die "openssl is required when VS_BACKUP_PASSPHRASE_FILE is set"
  ENCRYPT_MODE="openssl"
elif [[ -n "$AGE_RECIPIENT" ]]; then
  command -v age >/dev/null 2>&1 || die "age is required when VS_BACKUP_AGE_RECIPIENT is set"
  ENCRYPT_MODE="age"
fi

WANT_MEDIA=0
if [[ -n "$MEDIA_DIR" ]]; then
  [[ -d "$MEDIA_DIR" ]] || die "VS_BACKUP_MEDIA_DIR does not exist or is not a directory: $MEDIA_DIR"
  WANT_MEDIA=1
else
  include_media_lc="$(printf '%s' "$INCLUDE_MEDIA" | tr '[:upper:]' '[:lower:]')"
  case "$include_media_lc" in
    1|true|yes) WANT_MEDIA=1 ;;
    0|false|no|"") WANT_MEDIA=0 ;;
    *) die "Invalid VS_BACKUP_INCLUDE_MEDIA value: '$INCLUDE_MEDIA' (expected true/false/1/0/yes/no)" ;;
  esac
fi

RESOLVED_OFFSITE_TOOL=""
if [[ -n "$OFFSITE_URI" ]]; then
  case "$OFFSITE_TOOL" in
    aws)
      RESOLVED_OFFSITE_TOOL="aws"
      ;;
    rclone)
      RESOLVED_OFFSITE_TOOL="rclone"
      ;;
    auto|"")
      if [[ "$OFFSITE_URI" == s3://* ]]; then
        RESOLVED_OFFSITE_TOOL="aws"
      else
        RESOLVED_OFFSITE_TOOL="rclone"
      fi
      ;;
    *)
      die "Invalid VS_BACKUP_OFFSITE_TOOL value: '$OFFSITE_TOOL' (expected auto, aws, or rclone)"
      ;;
  esac
  command -v "$RESOLVED_OFFSITE_TOOL" >/dev/null 2>&1 || die "Off-site sync tool '$RESOLVED_OFFSITE_TOOL' not found on PATH"
fi

cleanup() {
  if (( VERIFY_STARTED == 1 )); then
    docker rm -f "$VERIFY_NAME" >/dev/null 2>&1 || true
  fi
  rm -f "$DEST"/*.part "$DEST"/*.tmp "$TEXTFILE_DIR/vs_backup.prom.tmp" 2>/dev/null || true
  if [[ "$ENCRYPT_MODE" != "none" ]]; then
    rm -f "$OUT" "$MEDIA_OUT" 2>/dev/null || true
  fi
}
trap cleanup EXIT

sha256_hex() {
  local target="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$target" | awk '{print $1}'
  else
    shasum -a 256 "$target" | awk '{print $1}'
  fi
}

write_sha256_sidecar() {
  local target="$1"
  local sum base
  sum="$(sha256_hex "$target")"
  base="$(basename "$target")"
  printf '%s  %s\n' "$sum" "$base" > "$target.sha256.tmp"
  chmod 600 "$target.sha256.tmp"
  mv "$target.sha256.tmp" "$target.sha256"
}

file_bytes() {
  wc -c < "$1" | tr -d '[:space:]'
}

json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/\\r}"
  s="${s//$'\t'/\\t}"
  printf '%s' "$s"
}

cd "$APP_DIR"
mkdir -p "$DEST" && chmod 700 "$DEST"
tag="$(tr -d '[:space:]' < "$APP_DIR/CURRENT_TAG")"
compose() { VS_IMAGE_TAG="$tag" docker compose -f compose.prod.yaml "$@"; }

# --- 1. Logical Postgres dump + disposable restore verification ---
compose exec -T postgres pg_dump -U video -d video_studio -Fc --no-owner > "$OUT.part"
[[ -s "$OUT.part" ]] || die "pg_dump produced an empty file"
chmod 600 "$OUT.part"
mv "$OUT.part" "$OUT"

VERIFY_STARTED=1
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
tables="$(docker exec "$VERIFY_NAME" psql -U postgres -d verify -At -c "$tables_sql" | tr -d '[:space:]')"

for i in 0 1 2; do
  if [[ -z "${restored[$i]:-}" ]] || [[ -z "${live[$i]:-}" ]] || (( restored[i] > live[i] )); then
    log "VERIFY FAILED: live tenants/jobs/api_keys=${live[*]:-none} restored=${restored[*]:-none} ($OUT)"
    exit 1
  fi
done

docker rm -f "$VERIFY_NAME" >/dev/null 2>&1 || true
VERIFY_STARTED=0

raw_artifacts=("$OUT")

# --- 2. Optional media volume archive ---
if (( WANT_MEDIA == 1 )); then
  if [[ -n "$MEDIA_DIR" ]]; then
    COPYFILE_DISABLE=1 tar \
      --exclude=.attempts \
      --exclude='*/.attempts' \
      --exclude='*/work' \
      -czf "$MEDIA_OUT.part" \
      -C "$MEDIA_DIR" .
  else
    compose run --rm --no-deps -T --entrypoint tar worker \
      --exclude=.attempts \
      --exclude='*/.attempts' \
      --exclude='*/work' \
      -czf - -C /data . > "$MEDIA_OUT.part"
  fi
  [[ -s "$MEDIA_OUT.part" ]] || die "Media archive is empty"
  gzip_rc=0
  gzip -t "$MEDIA_OUT.part" 2>/dev/null || gzip_rc=$?
  if (( gzip_rc != 0 && gzip_rc != 2 )) || ! tar -tzf "$MEDIA_OUT.part" >/dev/null 2>&1; then
    die "Media archive failed gzip/tar integrity check"
  fi
  chmod 600 "$MEDIA_OUT.part"
  mv "$MEDIA_OUT.part" "$MEDIA_OUT"
  raw_artifacts+=("$MEDIA_OUT")
fi

# --- 3. Optional encryption at rest ---
final_artifacts=()
for src in "${raw_artifacts[@]}"; do
  case "$ENCRYPT_MODE" in
    openssl)
      openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -salt \
        -pass "file:$PASSPHRASE_FILE" \
        -in "$src" \
        -out "$src.enc.part"
      [[ -s "$src.enc.part" ]] || die "OpenSSL encryption produced an empty file for $src"
      chmod 600 "$src.enc.part"
      mv "$src.enc.part" "$src.enc"
      rm -f "$src"
      final_artifacts+=("$src.enc")
      ;;
    age)
      age -r "$AGE_RECIPIENT" -o "$src.age.part" "$src"
      [[ -s "$src.age.part" ]] || die "age encryption produced an empty file for $src"
      chmod 600 "$src.age.part"
      mv "$src.age.part" "$src.age"
      rm -f "$src"
      final_artifacts+=("$src.age")
      ;;
    none)
      chmod 600 "$src"
      final_artifacts+=("$src")
      ;;
  esac
done

# --- 4. SHA-256 checksums + JSON manifest ---
artifact_json_entries=()
for artifact in "${final_artifacts[@]}"; do
  write_sha256_sidecar "$artifact"
  art_name="$(basename "$artifact")"
  art_sha="$(sha256_hex "$artifact")"
  art_bytes="$(file_bytes "$artifact")"
  artifact_json_entries+=(
    "$(printf '    {"filename": "%s", "sha256": "%s", "bytes": %s}' \
      "$(json_escape "$art_name")" "$art_sha" "$art_bytes")"
  )
done

artifacts_joined=""
for idx in "${!artifact_json_entries[@]}"; do
  if (( idx > 0 )); then
    artifacts_joined+=","$'\n'
  fi
  artifacts_joined+="${artifact_json_entries[$idx]}"
done

cat > "$MANIFEST.tmp" <<EOF
{
  "stamp": "$(json_escape "$STAMP")",
  "tag": "$(json_escape "$tag")",
  "encrypted": "$ENCRYPT_MODE",
  "restored_counts": {
    "tenants": ${restored[0]},
    "jobs": ${restored[1]},
    "api_keys": ${restored[2]}
  },
  "artifacts": [
$artifacts_joined
  ]
}
EOF
chmod 600 "$MANIFEST.tmp"
mv "$MANIFEST.tmp" "$MANIFEST"
write_sha256_sidecar "$MANIFEST"

# --- 5. Optional off-site replication ---
if [[ -n "$OFFSITE_URI" ]]; then
  remote_prefix="${OFFSITE_URI%/}/$STAMP"
  sync_files=()
  for artifact in "${final_artifacts[@]}"; do
    sync_files+=("$artifact" "$artifact.sha256")
  done
  sync_files+=("$MANIFEST" "$MANIFEST.sha256")

  for local_file in "${sync_files[@]}"; do
    base_name="$(basename "$local_file")"
    if [[ "$RESOLVED_OFFSITE_TOOL" == "aws" ]]; then
      if [[ -n "$S3_ENDPOINT_URL" ]]; then
        aws --endpoint-url "$S3_ENDPOINT_URL" s3 cp "$local_file" "$remote_prefix/$base_name" >/dev/null
      else
        aws s3 cp "$local_file" "$remote_prefix/$base_name" >/dev/null
      fi
    else
      rclone copyto "$local_file" "$remote_prefix/$base_name"
    fi
  done
  log "off-site sync ok: $remote_prefix/ (${#sync_files[@]} files via $RESOLVED_OFFSITE_TOOL)"
fi

# --- 6. Local retention pruning (runs only after verify + media + encryption + off-site sync succeed) ---
# POSIX find `-mtime +N` matches files with floor(age / 86400s) > N, i.e. age >= (N + 1) days.
# Using `+$((RETENTION_DAYS - 1))` prunes files >= RETENTION_DAYS full 24h days old while keeping younger ones.
if (( RETENTION_DAYS > 0 )); then
  prune_mtime=$(( RETENTION_DAYS - 1 ))
  find "$DEST" -maxdepth 1 -type f -name 'video_studio-*' ! -name "*$STAMP*" -mtime +"$prune_mtime" -delete
fi

primary_artifact="${final_artifacts[0]}"
log "backup ok: $primary_artifact ($(file_bytes "$primary_artifact") bytes, $tables tables, encrypted=$ENCRYPT_MODE, restored tenants/jobs/api_keys=${restored[*]})"

# --- 7. Advance Prometheus textfile gauge last ---
# Exposed by node-exporter's textfile collector; the BackupStale alert fires when this stops advancing.
mkdir -p "$TEXTFILE_DIR"
printf '# HELP vs_backup_last_success_timestamp_seconds Unix time of the last verified database backup.\n# TYPE vs_backup_last_success_timestamp_seconds gauge\nvs_backup_last_success_timestamp_seconds %s\n' \
  "$(date -u +%s)" > "$TEXTFILE_DIR/vs_backup.prom.tmp"
mv "$TEXTFILE_DIR/vs_backup.prom.tmp" "$TEXTFILE_DIR/vs_backup.prom"
