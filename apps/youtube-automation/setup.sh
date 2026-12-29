#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -d ".venv" ]; then
  echo "Creating virtualenv..."
  python3 -m venv .venv
fi

source .venv/bin/activate
pip install --upgrade pip >/dev/null
pip install -r requirements.txt

echo
echo "Done. To use the tool:"
echo "  source .venv/bin/activate"
echo "  ./video2pdf.py <youtube_url>"
