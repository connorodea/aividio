#!/usr/bin/env bash
# Back up the Compose deployment: Postgres (pg_dump -Fc) + the video_data volume (/data).
# Usage: scripts/backup.sh DEST_DIR
# Writes DEST_DIR/<UTC timestamp>/{db.dump,data.tar.gz,MANIFEST.json}. On failure the directory is kept with a
# FAILED file explaining why, so a partial backup can never be mistaken for a good one.
set -Eeuo pipefail
cd "$(dirname "$0")/.."

DEST=${1:?usage: scripts/backup.sh DEST_DIR}
mkdir -p "$DEST"
OUT="$(cd "$DEST" && pwd)/$(date -u +%Y%m%dT%H%M%SZ)"
[[ -e "$OUT" ]] && { echo "refusing to overwrite $OUT" >&2; exit 1; }
mkdir "$OUT"
trap 'echo "failed at line $LINENO: $BASH_COMMAND" > "$OUT/FAILED"; echo "BACKUP FAILED (see $OUT/FAILED)" >&2' ERR

sha() { shasum -a 256 "$1" | cut -d" " -f1; }
size() { wc -c < "$1" | tr -d " "; }

echo "[1/4] database dump"
docker compose exec -T postgres pg_dump -U video -d video_studio -Fc > "$OUT/db.dump"
[[ -s "$OUT/db.dump" ]]

echo "[2/4] media volume archive"
docker compose run --rm --no-deps -T --entrypoint tar worker czf - -C /data . > "$OUT/data.tar.gz"
gzip -t "$OUT/data.tar.gz"

echo "[3/4] schema revision"
REV=$(docker compose exec -T postgres psql -U video -d video_studio -Atc "select version_num from alembic_version")

echo "[4/4] manifest"
python3 - "$OUT" "$REV" "$(sha "$OUT/db.dump")" "$(size "$OUT/db.dump")" \
  "$(sha "$OUT/data.tar.gz")" "$(size "$OUT/data.tar.gz")" <<'PY'
import json, sys, datetime
out, rev, db_sha, db_size, data_sha, data_size = sys.argv[1:]
manifest = {"created_at": datetime.datetime.now(datetime.UTC).isoformat(), "alembic_revision": rev,
            "files": {"db.dump": {"sha256": db_sha, "bytes": int(db_size)},
                      "data.tar.gz": {"sha256": data_sha, "bytes": int(data_size)}}}
open(f"{out}/MANIFEST.json", "w").write(json.dumps(manifest, indent=2) + "\n")
PY
echo "backup ok: $OUT"
