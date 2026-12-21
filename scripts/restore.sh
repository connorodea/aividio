#!/usr/bin/env bash
# Restore a backup made by scripts/backup.sh. DESTRUCTIVE: replaces the database and the /data volume.
# Usage: scripts/restore.sh BACKUP_DIR --yes
set -Eeuo pipefail
cd "$(dirname "$0")/.."

DIR=${1:?usage: scripts/restore.sh BACKUP_DIR --yes}
[[ "${2:-}" == "--yes" ]] || { echo "refusing to restore without --yes (this replaces all data)" >&2; exit 2; }
[[ -f "$DIR/MANIFEST.json" && ! -e "$DIR/FAILED" ]] || { echo "$DIR is not a complete backup" >&2; exit 1; }

echo "[1/5] verifying checksums"
for f in db.dump data.tar.gz; do
  want=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['files'][sys.argv[2]]['sha256'])" \
         "$DIR/MANIFEST.json" "$f")
  got=$(shasum -a 256 "$DIR/$f" | cut -d" " -f1)
  [[ "$want" == "$got" ]] || { echo "checksum mismatch for $f" >&2; exit 1; }
done

echo "[2/5] stopping api and worker"
docker compose stop api worker >/dev/null
trap 'echo "RESTORE FAILED at line $LINENO; api/worker left stopped" >&2' ERR

echo "[3/5] restoring database"
docker compose exec -T postgres pg_restore -U video -d video_studio --clean --if-exists --no-owner \
  < "$DIR/db.dump"

echo "[4/5] restoring media volume"
docker compose run --rm --no-deps -T --entrypoint sh worker \
  -c 'find /data -mindepth 1 -delete && tar xzf - -C /data' < "$DIR/data.tar.gz"

echo "[5/5] starting api and worker"
docker compose up -d --wait api worker >/dev/null
jobs=$(docker compose exec -T postgres psql -U video -d video_studio -Atc "select count(*) from jobs")
echo "restore ok: $jobs jobs, revision $(docker compose exec -T postgres psql -U video -d video_studio -Atc \
  'select version_num from alembic_version')"
