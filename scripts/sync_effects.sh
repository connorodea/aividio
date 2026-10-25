#!/usr/bin/env bash
# Copy the FilmFusion effects pack (built by scripts/effects_pack.py) to the production server.
# Usage: scripts/sync_effects.sh [--dry-run] [PACK_DIR]   (--dry-run only prints the commands)
#   PACK_DIR defaults to /Volumes/ToshibaODEA/agent-runs/legacy-effects/pack (or $VS_EFFECTS_PACK).
#   Target: $VS_SYNC_HOST (default HetznerVS):/opt/video-studio/effects, mounted read-only into the worker as
#   /effects (deploy/server/compose.prod.yaml).
# Asset files go first and the manifest last, so a running worker never reads a manifest that points at files
# that are not there yet. Nothing on the server is deleted: ids are stable and the manifest decides what is used.
# After the first sync, restart the worker so it sees the mount: vs-deploy.sh <current tag>.
set -euo pipefail
dry=0
if [[ "${1:-}" == "--dry-run" ]]; then dry=1; shift; fi
pack="${1:-${VS_EFFECTS_PACK:-/Volumes/ToshibaODEA/agent-runs/legacy-effects/pack}}"
host="${VS_SYNC_HOST:-HetznerVS}"
dest=/opt/video-studio/effects
manifest="$pack/effects-manifest.json"

[[ -f "$manifest" ]] || { echo "no effects-manifest.json in $pack (run scripts/effects_pack.py first)" >&2; exit 1; }
# Every file the manifest lists must exist locally before anything is copied.
python3 - "$pack" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
m = json.loads((root / "effects-manifest.json").read_text())
missing = [a["path"] for a in m["assets"] if not (root / a["path"]).is_file()]
if missing:
    sys.exit(f"{len(missing)} manifest files missing locally, e.g. {missing[:3]}")
print(f"pack ok: {len(m['assets'])} assets, {m['total_bytes'] / 1e6:.0f} MB")
PY

# --dry-run prints the commands and touches nothing on the server (not even ssh or rsync --dry-run).
run() {
  if ((dry)); then printf '%q ' "$@"; echo; else "$@"; fi
}
# shellcheck disable=SC2054  # the comma belongs to rsync's --chmod value
opts=(-a --human-readable --stats --chmod=D755,F644)
# shellcheck disable=SC2029  # $dest is meant to expand locally
run ssh "$host" "mkdir -p $dest"
run rsync "${opts[@]}" --exclude effects-manifest.json --exclude .build-cache.json --exclude '*.tmp' "$pack/" "$host:$dest/"
run rsync "${opts[@]}" "$manifest" "$host:$dest/effects-manifest.json"
if ((dry)); then
  echo "dry run: nothing was copied"
  exit 0
fi
local_sha=$(shasum -a 256 "$manifest" | cut -d' ' -f1)
# shellcheck disable=SC2029
remote_sha=$(ssh "$host" "sha256sum $dest/effects-manifest.json" | cut -d' ' -f1)
[[ "$local_sha" == "$remote_sha" ]] || { echo "manifest checksum mismatch after sync" >&2; exit 1; }
echo "synced to $host:$dest (manifest sha256 $local_sha)"
