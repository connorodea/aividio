#!/usr/bin/env bash
# Ship a Video Studio release: server images to the VPS and the signed Mac app to GitHub Releases.
#   scripts/release.sh <X.Y.Z> [--skip-gate] [--server-only | --app-only]
# Server: builds linux/arm64 images, streams them over SSH (`docker load`), then runs vs-deploy.sh, which
# health-checks and rolls back on failure. Every user gets the server update immediately.
# App: builds, signs and notarizes the DMG and publishes it to the public releases-only repo; installed apps see
# the new version through their update check. Run from a clean checkout of main.
set -euo pipefail

VERSION="${1:?usage: release.sh <X.Y.Z> [--skip-gate] [--server-only | --app-only]}"
shift
SKIP_GATE=0 DO_SERVER=1 DO_APP=1
for arg in "$@"; do
  case "$arg" in
    --skip-gate) SKIP_GATE=1 ;;
    --server-only) DO_APP=0 ;;
    --app-only) DO_SERVER=0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "version must be X.Y.Z" >&2; exit 2; }

SSH_HOST="${VS_SSH_HOST:-HetznerVS}"
SERVER_URL="${VS_SERVER_URL:-https://studio.medicalrxlab.com}"
RELEASES_REPO="${VS_RELEASES_REPO:-connorodea/video-studio-releases}"
REMOTE_DIR=/opt/video-studio
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

[[ "$(git branch --show-current)" == "main" ]] || { echo "release from main" >&2; exit 1; }
[[ -z "$(git status --porcelain)" ]] || { echo "working tree is not clean" >&2; exit 1; }
git fetch -q origin main
[[ "$(git rev-parse HEAD)" == "$(git rev-parse origin/main)" ]] || { echo "main is not in sync with origin" >&2; exit 1; }
git rev-parse -q --verify "refs/tags/v$VERSION" >/dev/null && { echo "tag v$VERSION already exists" >&2; exit 1; }

code_version="$(python3 -c 'import re,sys; print(re.search(r"^version = \"([^\"]+)\"", open("pyproject.toml").read(), re.M).group(1))')"
[[ "$code_version" == "$VERSION" ]] || { echo "pyproject.toml says $code_version; bump it to $VERSION first" >&2; exit 1; }
grep -q "__version__ = \"$VERSION\"" src/video_studio/__init__.py || { echo "src/video_studio/__init__.py is not $VERSION" >&2; exit 1; }

# Fail before touching the server if the app half of the release cannot finish.
if (( DO_APP )); then
  security find-identity -v -p codesigning | grep -q "Developer ID Application" \
    || { echo "no Developer ID Application identity; use --server-only or install the certificate" >&2; exit 1; }
  xcrun notarytool history --keychain-profile "${VS_NOTARY_PROFILE:-vs-notary}" >/dev/null 2>&1 \
    || { echo "notarytool profile not usable (missing, or an Apple agreement is pending)" >&2; exit 1; }
fi

(( SKIP_GATE )) || scripts/gate.sh --web

if (( DO_SERVER )); then
  for name in api web; do
    context=.; [[ "$name" == web ]] && context=web
    docker build --pull --platform linux/arm64 -t "video-studio-$name:$VERSION" "$context"
  done
  echo "streaming images to $SSH_HOST"
  docker save "video-studio-api:$VERSION" "video-studio-web:$VERSION" | gzip -1 | ssh "$SSH_HOST" 'gunzip | docker load'
  scp deploy/server/compose.prod.yaml deploy/server/vs-deploy.sh "$SSH_HOST:$REMOTE_DIR/"
  ssh "$SSH_HOST" "chmod 755 $REMOTE_DIR/vs-deploy.sh && $REMOTE_DIR/vs-deploy.sh $VERSION"
  curl -fsS "$SERVER_URL/ready" >/dev/null && echo "server $VERSION is live at $SERVER_URL"
fi

if (( DO_APP )); then
  dmg="$(macapp/build.sh "$VERSION" "$SERVER_URL" | tail -1)"
  notes="Video Studio $VERSION for macOS 13+ (Apple silicon and Intel). Open the DMG and drag Video Studio to Applications."
  unset GITHUB_TOKEN
  gh release create "v$VERSION" "$dmg" --repo "$RELEASES_REPO" --title "Video Studio $VERSION" --notes "$notes"
fi

git tag -a "v$VERSION" -m "Video Studio $VERSION"
git push -q origin "v$VERSION"
echo "released $VERSION"
