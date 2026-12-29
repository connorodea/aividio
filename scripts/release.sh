#!/usr/bin/env bash
# Aividio releases: plan is read-only; publish creates an immutable source tag and draft release.
# Usage: scripts/release.sh plan X.Y.Z
#        AIVIDIO_RELEASE_DIR=/external/path scripts/release.sh publish X.Y.Z --notes-file FILE [--mac]
# Publishing never deploys a server. Finalize the draft after checking the uploaded assets.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
ACTION="${1:?usage: release.sh plan|publish X.Y.Z}"
VERSION="${2:?version required}"
SERVER_URL="${VS_SERVER_URL:-https://studio.aividio.com}"
shift 2
[[ "$ACTION" == plan || "$ACTION" == publish ]] || { echo 'use plan or publish' >&2; exit 2; }
NOTES="" MAC=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --notes-file) [[ $# -ge 2 ]] || exit 2; NOTES="$2"; shift 2 ;;
    --mac) MAC=1; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
uv run --no-sync python scripts/release_manifest.py create "$VERSION"
[[ "$ACTION" == publish ]] || exit 0
[[ -n "$NOTES" && -f "$NOTES" ]] || { echo '--notes-file is required' >&2; exit 1; }
OUT="${AIVIDIO_RELEASE_DIR:?set AIVIDIO_RELEASE_DIR to an external release archive}"
mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)/v$VERSION"
[[ "$OUT" != "$ROOT"/* ]] || { echo 'release artifacts must be outside the source checkout' >&2; exit 1; }
[[ ! -e "$OUT" ]] || { echo 'release directory exists; preserve it and choose an empty archive path' >&2; exit 1; }
[[ "$(git remote get-url origin)" =~ ^(https://github.com/|git@github.com:)connorodea/aividio(\.git)?$ ]] || exit 1
[[ "$(git branch --show-current)" == main && -z "$(git status --porcelain)" ]] || { echo 'publish from clean main' >&2; exit 1; }
git fetch origin main --tags
SHA="$(git rev-parse HEAD)"
[[ "$SHA" == "$(git rev-parse origin/main)" ]] || { echo 'main is not synchronized' >&2; exit 1; }
if git rev-parse --verify "refs/tags/v$VERSION" >/dev/null 2>&1; then
  [[ "$(git rev-parse "v$VERSION^{commit}")" == "$SHA" ]] || { echo 'release tag already names another commit' >&2; exit 1; }
fi
# Always check the active account immediately before each gh invocation.
github() {
  unset GITHUB_TOKEN
  auth="$(gh auth status --active --hostname github.com 2>&1)"
  [[ "$auth" == *'account connorodea'* && "$auth" == *'Active account: true'* ]] || { echo 'connorodea authentication required' >&2; return 1; }
  gh "$@"
}
# A failed API lookup must not be treated as proof that a release is absent.
existing="$(github api "repos/connorodea/aividio/releases?per_page=100")"
if printf '%s' "$existing" | uv run --no-sync python -c 'import json,sys; v=sys.argv[1]; sys.exit(0 if any(r["tag_name"] == v for r in json.load(sys.stdin)) else 1)' "v$VERSION"; then
  echo 'release already exists; never replace published assets' >&2; exit 1
fi
require_source() {
  [[ "$(git rev-parse HEAD)" == "$SHA" && -z "$(git status --porcelain)" ]] || { echo 'source changed during release' >&2; exit 1; }
}
scripts/gate.sh --web
require_source
mkdir "$OUT"
uv build --out-dir "$OUT"
if (( MAC )); then
  AIVIDIO_MAC_BUILD_DIR="$OUT/mac-build" macapp/build.sh "$VERSION" "$SERVER_URL"
  cp "$OUT/mac-build/Aividio-$VERSION.dmg" "$OUT/"
fi
args=()
assets=()
for f in "$OUT"/*.whl "$OUT"/*.tar.gz "$OUT"/*.dmg; do
  [[ -f "$f" ]] || continue
  args+=(--asset "$f"); assets+=("$f")
done
require_source
uv run --no-sync python scripts/release_manifest.py create "$VERSION" --source-commit "$SHA" "${args[@]}" > "$OUT/release-manifest.json"
uv run --no-sync python scripts/release_manifest.py verify "$OUT/release-manifest.json" --source-root "$ROOT"
cp "$NOTES" "$OUT/RELEASE-NOTES.md"
require_source
if ! git rev-parse --verify "refs/tags/v$VERSION" >/dev/null 2>&1; then
  git tag -a "v$VERSION" -m "Aividio $VERSION" "$SHA"
fi
[[ "$(git rev-parse "v$VERSION^{commit}")" == "$SHA" ]] || { echo 'release tag names another commit' >&2; exit 1; }
require_source
git push origin "refs/tags/v$VERSION"
require_source
github release create "v$VERSION" "${assets[@]}" "$OUT/release-manifest.json" --repo connorodea/aividio \
  --verify-tag --draft --title "Aividio $VERSION" --notes-file "$NOTES"
echo "Draft release created. Verify assets before publishing. Source: $SHA. No server was changed."
