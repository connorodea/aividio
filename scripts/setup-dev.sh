#!/usr/bin/env bash
# Install Aividio's locked development/runtime environment. Safe to run again.
# Usage: scripts/setup-dev.sh [--skip-system-tools] [--skip-web] [--skip-fonts]
set -euo pipefail
cd "$(dirname "$0")/.."
system_tools=1
web=1
fonts=1
while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-system-tools) system_tools=0 ;;
    --skip-web) web=0 ;;
    --skip-fonts) fonts=0 ;;
    -h|--help) sed -n '2,3p' "$0"; exit 0 ;;
    *) echo "unknown setup option: $1" >&2; exit 2 ;;
  esac
  shift
done

echo "[1/6] Checking native tools"
if [[ "$system_tools" == 1 && "$(uname -s)" == Darwin ]]; then
  command -v brew >/dev/null || { echo "Homebrew is required for Brewfile dependencies." >&2; exit 1; }
  if ! brew bundle check --file=Brewfile >/dev/null 2>&1; then
    HOMEBREW_NO_AUTO_UPDATE=1 brew bundle install --file=Brewfile --no-upgrade
  fi
  if [[ -d "$(brew --prefix)/opt/node@24/bin" ]]; then
    export PATH="$(brew --prefix)/opt/node@24/bin:$PATH"
  fi
fi

required=(uv ffmpeg ffprobe magick espeak-ng gitleaks)
[[ "$web" == 0 ]] || required+=(node pnpm)
for tool in "${required[@]}"; do
  command -v "$tool" >/dev/null || { echo "missing dependency: $tool (see Brewfile)" >&2; exit 1; }
done

git config --local core.hooksPath .githooks
git config --local blame.ignoreRevsFile .git-blame-ignore-revs
git config --local pull.ff only
git config --local fetch.prune true
git config --local push.autoSetupRemote true

echo "[2/6] Installing locked Python packages"
uv sync --locked --all-extras
echo "[3/6] Checking local settings"
uv run --no-sync python scripts/setup_config.py
echo "[4/6] Checking font assets"
if [[ "$fonts" == 1 && "${VS_SKIP_FONT_FETCH:-0}" != 1 ]]; then
  uv run --no-sync python scripts/fetch_fonts.py
fi
echo "[5/6] Checking dashboard and browser packages"
if [[ "$web" == 1 ]]; then
  node -e 'if (Number(process.versions.node.split(".")[0]) !== 24) { console.error("Aividio uses Node 24; install Brewfile dependencies."); process.exit(1); }'
  pnpm --dir web install --frozen-lockfile
  pnpm --dir web exec playwright install chromium
fi

echo "[6/6] Checking Aividio and local media tools"
uv run --no-sync aividio --version
uv run --no-sync aividio doctor --local
echo "Aividio dependencies are ready. Run: uv run --all-extras aividio --help"
